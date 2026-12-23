"""Tests of the tools that need no game files: made-up inputs (fixtures.py),
laid out as the real ones are.

    .venv/bin/python -I tools/test/test_tools.py
"""
import json
import os
import random
import struct
import sys
import tempfile
import unittest

import pefile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
for _d in ('disc', 'gen', 'install'):
    sys.path.insert(0, os.path.join(REPO, 'tools', _d))
sys.path.insert(0, HERE)

import cab  # noqa: E402
import data_code_ptrs  # noqa: E402
import fixtures  # noqa: E402
import install  # noqa: E402
import iso  # noqa: E402
import lzx  # noqa: E402
import modules  # noqa: E402
import msi  # noqa: E402
import rebase  # noqa: E402

# ---- what every recomp's repository has -------------------------------------

class Lock(unittest.TestCase):
    """app/pcrecomp.lock, read as the release and CI scripts read it."""

    def test_lock(self):
        with open(os.path.join(REPO, 'app', 'pcrecomp.lock')) as f:
            rows = [line.rstrip('\n') for line in f if not line.startswith('#') and line.strip()]
        self.assertEqual([r.split('=')[0] for r in rows], ['repository', 'ref'])
        self.assertRegex(rows[0], r'^repository=[\w.-]+/[\w.-]+$')
        self.assertRegex(rows[1], r'^ref=[0-9a-f]{40}$')        # a commit, never a branch: builds repeat


class Modules(unittest.TestCase):
    """tools/gen/modules.py: a base used twice, or in the guest's heap, faults far from here."""

    def test_table(self):
        names, files, bases = ([m[i] for m in modules.MODULES] for i in range(3))
        for column in (names, [f.lower() for f in files], bases):
            self.assertEqual(len(column), len(set(column)))
        for name, _, base, stamp in modules.MODULES:
            self.assertEqual(base % 0x10000, 0, name)                # where Windows would map one
            self.assertTrue(0x00400000 <= base < 0x10000000 or base >= 0x70000000, name)
            self.assertTrue(0 < stamp < 1 << 32, name)
            self.assertEqual(modules.by_name(name)[0], name)
        self.assertLessEqual(modules.ON_DEMAND, set(names))
        self.assertTrue(modules.ON_DEMAND)
        with self.assertRaises(KeyError):
            modules.by_name('no such module')


class Iso(unittest.TestCase):
    FILES = {'Autorun/english.tre': b'tree' * 700, 'Data/Long name, mixed Case.txt': b'x' * 5000,
             'Data/deep/er/file.bin': bytes(range(256)) * 9, 'readme.txt': b'', 'Empty/': b''}

    def test_joliet(self):
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'a.iso')
            fixtures.make_iso(p, self.FILES)
            out, seen = os.path.join(t, 'out'), []
            self.assertEqual(iso.extract(p, out, lambda done, total: seen.append((done, total))), 4)
            for name, data in self.FILES.items():
                if name.endswith('/'):
                    self.assertTrue(os.path.isdir(os.path.join(out, name)))
                    continue
                with open(os.path.join(out, name), 'rb') as f:
                    self.assertEqual(f.read(), data, name)
            total = sum(map(len, self.FILES.values()))
            self.assertEqual(seen[-1], (total, total))
            self.assertEqual(os.path.getmtime(os.path.join(out, 'readme.txt')), 953897400)   # 24 March 2000, 12:30 at GMT+1

    def test_plain_names(self):
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'a.iso')
            fixtures.make_iso(p, {'Data/file.txt': b'1'}, joliet=False)
            self.assertEqual([e[0] for e in iso.files(p)], ['DATA/', 'DATA/FILE.TXT'])

    def test_folder_of_many_sectors(self):
        files = {f'many/a file with quite a long name {i:03}.dat': bytes([i]) for i in range(100)}
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'a.iso')
            fixtures.make_iso(p, files)
            self.assertEqual({e[0] for e in iso.files(p)}, set(files) | {'many/'})

    def test_truncated_and_not_an_iso(self):
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'a.iso')
            fixtures.make_iso(p, {'a.bin': b'1' * 9000}, joliet=False)
            lba = iso.files(p)[0][1]
            os.truncate(p, (lba + 1) * 2048)
            with self.assertRaises((SystemExit, ValueError)):
                iso.extract(p, os.path.join(t, 'out'))
            with open(p, 'wb') as f:
                f.write(b'\0' * 2048 * 40)
            with self.assertRaises((SystemExit, ValueError)):
                iso.files(p)


class Cab(unittest.TestCase):
    FILES = {'a.txt': b'hello', 'Data\\big.bin': random.Random(1).randbytes(50000) + b'again' * 9000,
             'far.bin': random.Random(4).randbytes(20000) * 4, 'empty': b''}

    @staticmethod
    def unpack(*parts):
        got = {}
        cab.CabinetSet([cab.Part(p) for p in parts]).extract(lambda n, d, m: got.__setitem__(n, (d, m)))
        return got

    def test_stored_and_mszip(self):
        for kind in (0, 1):
            got = self.unpack(fixtures.make_cab(self.FILES, kind))
            self.assertEqual({n: d for n, (d, _) in got.items()},
                             {n.replace('\\', '/'): d for n, d in self.FILES.items()})
            self.assertEqual(got['a.txt'][1], 953899200)           # 24 March 2000, 12:00

    def test_inside_a_bigger_file(self):
        blob = fixtures.make_cab({'a.txt': b'hello'})
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'disc.iso')
            with open(p, 'wb') as f:
                f.write(b'x' * 777 + blob + b'y' * 99)
            got = {}
            cab.CabinetSet([cab.Part(p, 777, len(blob))]).extract(lambda n, d, m: got.__setitem__(n, d))
            self.assertEqual(got, {'a.txt': b'hello'})

    def test_file_and_block_across_two_cabinets(self):
        r = random.Random(2)
        first, span, last = (('one', r.randbytes(40000)), ('two', r.randbytes(90000)), ('three', r.randbytes(30000)))
        a, b = fixtures.make_cab_pair(first, span, last)
        self.assertEqual({n: d for n, (d, _) in self.unpack(a, b).items()}, dict([first, span, last]))
        with self.assertRaises(ValueError):                       # the wrong way round
            self.unpack(b, a)
        with self.assertRaises(ValueError):                       # the second one missing
            self.unpack(a)

    def test_bad_cabinets(self):
        good = fixtures.make_cab({'a.txt': b'hello' * 1000})
        for blob in (b'MZ' + good[2:], good[:-20], good.replace(b'CK', b'XX')):
            with self.assertRaises(ValueError):
                self.unpack(blob)

    def test_unsafe_names(self):
        for name in ('..\\..\\etc\\passwd', '\\abs', 'a\\\\b', ''):
            with self.assertRaises(ValueError):
                self.unpack(fixtures.make_cab({name: b'x'}))


class Bits:
    """An LZX input: bits, most significant first, in little-endian words."""

    def __init__(self):
        self.s = ''

    def put(self, value, n):
        self.s += format(value, f'0{n}b') if n else ''

    def bytes(self):
        s = self.s + '0' * (-len(self.s) % 16)
        return b''.join(struct.pack('<H', int(s[i:i + 16], 2)) for i in range(0, len(s), 16))


class Lzx(unittest.TestCase):
    def test_stored_block(self):
        data = b'stored bytes'
        b = Bits()
        b.put(0, 1)                                               # no E8 translation
        b.put(3, 3)
        b.put(len(data), 24)
        blob = b.bytes() + struct.pack('<III', 1, 1, 1) + data
        self.assertEqual(b''.join(lzx.LZX(15, blob).frames([len(data)])), data)

    def test_verbatim_block(self):
        """Literals of 8 bits (codes 1xxxxxxx for bytes 0 to 127) and one match
        symbol of 1 bit: offset 1, 8 bytes, so it repeats the last byte."""
        text = b'LZX, literally: a'
        b = Bits()
        b.put(0, 1)
        b.put(1, 3)
        b.put(len(text) + 8, 24)

        def pretree(*syms, bits=1):
            for i in range(20):
                b.put(bits if i in syms else 0, 4)

        def zeros(n):                                             # runs of 20 to 51, each sym 18
            while n:
                k = n if n <= 51 else min(51, n - 20)
                b.put(self.eighteen, self.width)
                b.put(k - 20, 5)
                n -= k
        pretree(9, 18, 19, bits=2)                                # (0 - 8) mod 17 = 9
        self.eighteen, self.width = 1, 2
        for _ in range(4):
            b.put(0, 2)
        for _ in range(31):                                       # sym 19: the next length, 4 times
            b.put(2, 2)
            b.put(0, 1)
            b.put(0, 2)
        zeros(128)
        self.width = 1
        pretree(16, 18)                                           # (0 - 1) mod 17 = 16
        zeros(30)
        b.put(0, 1)                                               # symbol 256 + (slot 3 << 3 | 6)
        zeros(30 * 8 - 31)
        pretree(18)
        self.eighteen = 0
        zeros(249)
        for c in text:
            b.put(0x80 | c, 8)
        b.put(0, 1)
        self.assertEqual(b''.join(lzx.LZX(15, b.bytes()).frames([len(text) + 8])), text + b'a' * 8)

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            lzx.LZX(14, b'')
        with self.assertRaises(ValueError):                       # block type 0
            list(lzx.LZX(15, b'\0' * 64).frames([100]))
        with self.assertRaises(ValueError):                       # three codes of one bit
            lzx.Tree([1, 1, 1])


class FakeDatabase(msi.Database):
    """An installer's tables, without the compound file they come in."""

    def __init__(self, tables):
        self.tables = tables

    def table(self, name):
        return self.tables.get(name, [])


def installer(files):
    """{'KEY': ('SHORT~1|Long name', size, folder key)} in a small folder tree."""
    return FakeDatabase({
        'Directory': [{'Directory': d, 'Directory_Parent': p, 'DefaultDir': n} for d, p, n in (
            ('TARGETDIR', '', 'SourceDir'), ('INSTALLDIR', 'TARGETDIR', 'GAME~1|The Game'),
            ('DATA', 'INSTALLDIR', 'DATA~1|Data files:src'), ('SAME', 'DATA', '.'), ('SYS', 'TARGETDIR', 'System32'))],
        'Component': [{'Component': 'c' + d, 'Directory_': d} for d in ('INSTALLDIR', 'DATA', 'SAME', 'SYS')],
        'File': [{'File': k, 'Component_': 'c' + d, 'FileName': n, 'FileSize': s, 'Sequence': i + 1}
                 for i, (k, (n, s, d)) in enumerate(files.items())]})


class Msi(unittest.TestCase):
    def test_stream_names(self):
        packed = chr(0x4840) + ''.join(chr(0x3800 + (a | b << 6)) for a, b in ((15, 44), (47, 40)))
        self.assertEqual(msi.stream_name(packed), '!File')
        self.assertEqual(msi.stream_name(chr(0x4800 + 10) + '\x05'), 'A\x05')

    def test_strings_and_columns(self):
        db = object.__new__(msi.Database)
        db.codepage, db.ref = 'cp1252', 2
        long = b'L' * 70000
        pool = b'\0' * 4 + struct.pack('<HH', 3, 1) + struct.pack('<HHI', 0, 1, len(long)) + struct.pack('<HH', 1, 1)
        db.strings = [''] + db._pool(pool, b'abc' + long + b'\xe9')
        self.assertEqual(db.strings, ['', 'abc', long.decode(), 'é'])
        db.streams = {'!T': ['!T']}
        db.stream = lambda name: struct.pack('<HH', 1, 3) + struct.pack('<HH', 0x8005, 0) + \
            struct.pack('<II', 0x80012345, 0x7FFFFFFF)
        self.assertEqual(db._table('T', [('S', msi.STRING), ('I', 2), ('J', 4)]),
                         [{'S': 'abc', 'I': 5, 'J': 0x12345}, {'S': 'é', 'I': None, 'J': -1}])

    def test_install_tree(self):
        db = installer({'K1': ('GAME.EXE', 3, 'INSTALLDIR'), 'K2': ('A~1.TXT|A long name.txt', 4, 'DATA'),
                        'K3': ('b.txt', 5, 'SAME'), 'K4': ('sys.dll', 6, 'SYS')})
        self.assertEqual(msi.install_tree(db), [('K1', 'GAME.EXE', 3, 1), ('K2', 'Data files/A long name.txt', 4, 2),
                                                ('K3', 'Data files/b.txt', 5, 3)])

    def test_unsafe_name(self):
        for name in ('..', 'x|../../evil', 'a\\b'):
            with self.assertRaises(ValueError):
                msi.install_tree(installer({'K': (name, 1, 'DATA')}))


class Sync(unittest.TestCase):
    """The installer's copy of the sources: a rebuild hangs on what it touches."""

    @staticmethod
    def write(path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(data)

    def test_sync(self):
        with tempfile.TemporaryDirectory() as t:
            a, b = os.path.join(t, 'a'), os.path.join(t, 'b')
            self.write(os.path.join(a, 'src', 'x.c'), b'1')
            self.write(os.path.join(a, 'src', 'sub', 'y.c'), b'2')
            self.write(os.path.join(a, 'src', '__pycache__', 'z.pyc'), b'3')
            self.write(os.path.join(a, 'one.txt'), b'4')
            rels = ['src', 'one.txt', 'not there']
            self.assertEqual(install.sync(a, rels, b), 3)
            self.assertFalse(os.path.exists(os.path.join(b, 'src', '__pycache__')))
            kept = os.path.join(b, 'src', 'x.c')
            os.utime(kept, (1000, 1000))
            os.utime(os.path.join(a, 'src', 'x.c'), (2000, 2000))
            self.assertEqual(install.sync(a, rels, b), 0)           # the same bytes: not written
            self.assertEqual(os.path.getmtime(kept), 1000)
            self.write(os.path.join(a, 'src', 'x.c'), b'changed')
            os.remove(os.path.join(a, 'src', 'sub', 'y.c'))
            self.assertEqual(install.sync(a, rels, b), 2)           # one written, one taken away
            with open(kept, 'rb') as f:
                self.assertEqual(f.read(), b'changed')
            self.assertFalse(os.path.exists(os.path.join(b, 'src', 'sub', 'y.c')))
            self.write(os.path.join(a, 'src', 'x.c'), b'CHANGED')   # the same size and time, other bytes
            for d in (a, b):
                os.utime(os.path.join(d, 'src', 'x.c'), (3000, 3000))
            self.assertEqual(install.sync(a, rels, b), 1)

    def test_tree_hash(self):
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'src', 'x.c')
            self.write(p, b'a\nb\n')
            h = install.tree_hash(os.path.join(t, 'src'))
            self.write(p, b'a\r\nb\r\n')                            # line ends do not count
            self.write(os.path.join(t, 'src', '.DS_Store'), b'x')
            self.assertEqual(install.tree_hash(os.path.join(t, 'src')), h)
            self.write(p, b'a\nc\n')
            self.assertNotEqual(install.tree_hash(os.path.join(t, 'src')), h)
            os.rename(p, os.path.join(t, 'src', 'y.c'))
            self.assertNotEqual(install.tree_hash(os.path.join(t, 'src')), h)

    def test_md5(self):
        with tempfile.TemporaryDirectory() as t:
            p, seen = os.path.join(t, 'x'), []
            self.write(p, b'abc')
            self.assertEqual(install.md5(p, seen.append), '900150983cd24fb0d6963f7d28e17f72')
            self.assertEqual(seen, [1.0])


class InstallFiles(unittest.TestCase):
    """The disc's files: named by the database, their bytes from the cabinet."""
    FILES = {'K1': ('GAME.EXE', 3, 'INSTALLDIR'), 'K2': ('A~1.TXT|A long name.txt', 4, 'DATA')}

    def run_it(self, blob, out):
        return install.install_files(installer(self.FILES), [cab.Part(blob)], out)

    def test_install(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(self.run_it(fixtures.make_cab({'K1': b'exe', 'K2': b'text'}), t), 2)
            with open(os.path.join(t, 'Data files', 'A long name.txt'), 'rb') as f:
                self.assertEqual(f.read(), b'text')

    def test_wrong_disc(self):
        for files in ({'K1': b'exe', 'K2': b'too long'}, {'K1': b'exe', 'K9': b'text'}):
            with tempfile.TemporaryDirectory() as t, self.assertRaises(install.Failed):
                self.run_it(fixtures.make_cab(files), t)


BASE = 0x10000000


class Rebase(unittest.TestCase):
    def test_rebase(self):
        code = struct.pack('<I', BASE + 0x2004) + b'\x90' * 12 + struct.pack('<I', BASE + 0x1000)
        data = struct.pack('<II', 0x10002000, BASE + 0x1010)
        with tempfile.TemporaryDirectory() as t:
            a, b = os.path.join(t, 'a.dll'), os.path.join(t, 'out', 'b.dll')
            fixtures.make_pe(a, BASE, [('.text', code, fixtures.CODE), ('.data', data, fixtures.DATA)],
                             [0x1000, 0x1010, 0x2004])
            rebase.rebase(a, 0x01000000, b)
            pe = pefile.PE(b)
            self.assertEqual(pe.OPTIONAL_HEADER.ImageBase, 0x01000000)
            self.assertEqual(pe.get_dword_at_rva(0x1000), 0x01002004)
            self.assertEqual(pe.get_dword_at_rva(0x1010), 0x01001000)
            self.assertEqual(pe.get_dword_at_rva(0x2004), 0x01001010)
            self.assertEqual(pe.get_dword_at_rva(0x2000), 0x10002000)      # a number that only looks like one
            pe.close()
            rebase.rebase(a, BASE, b)                                      # where it already is: the same bytes
            with open(a, 'rb') as f, open(b, 'rb') as g:
                self.assertEqual(f.read(), g.read())

    def test_no_relocations(self):
        with tempfile.TemporaryDirectory() as t:
            a = os.path.join(t, 'a.dll')
            fixtures.make_pe(a, BASE, [('.text', b'\xc3' * 16, fixtures.CODE)])
            with self.assertRaises(SystemExit):
                rebase.rebase(a, 0x01000000, os.path.join(t, 'b.dll'))


class DataCodePtrs(unittest.TestCase):
    def seeds(self, code, data, known):
        with tempfile.TemporaryDirectory() as t:
            dll, cat, out = (os.path.join(t, n) for n in ('a.dll', 'f.json', 's.json'))
            fixtures.make_pe(dll, BASE, [('.text', code, fixtures.CODE), ('.data', data, fixtures.DATA)])
            with open(cat, 'w') as f:
                json.dump({'functions': [{'address': a, 'end': b} for a, b in known]}, f)
            data_code_ptrs.main(dll, cat, out)
            with open(out) as f:
                return {s['address'] for s in json.load(f)}

    def test_pointers_in_data(self):
        text = BASE + 0x1000
        code = bytearray(b'\x55' * 0x100)
        code[0x3F] = code[0x4F] = code[0x5F] = 0xC3                # 0x40, 0x50 and 0x60 follow a ret
        rows = [0, text + 0x40, 0, text + 0x48, 0, text + 0x10, 0]  # a function; mid-function; already known
        got = self.seeds(bytes(code), struct.pack(f'<{len(rows)}I', *rows), [(text + 0x10, text + 0x20)])
        self.assertEqual(got, {text + 0x40})

    def test_table_and_hotpatch(self):
        text = BASE + 0x1000
        code = bytearray(b'\x55' * 0x100)
        code[0x7B:0x82] = b'\xcc' * 5 + b'\x8b\xff'                # /hotpatch: int3 padding, mov edi, edi
        table = [text + 0x24, text + 0x31, text + 0x42]            # a vtable: three in a row need no alignment
        self.assertEqual(self.seeds(bytes(code), struct.pack('<4I', *table, 0), []), set(table) | {text + 0x80})


if __name__ == '__main__':
    unittest.main()
