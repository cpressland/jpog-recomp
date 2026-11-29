#!/usr/bin/env python3
"""Jurassic Park: Operation Genesis lift driver: every module's catalog -> one folder of C.

Drives pcrecomp's shared `tools/lift/generate.py` + `lift32`, in the shape of
stl-recomp's run_lift.py (from tpw-recomp's), over the modules of
tools/gen/modules.py: Blue Tongue's Toshi DLLs, the game's own DLLs, the
shader DLLs and Intel's maths library, each rebased. Each module is lifted
at its own base, so its functions' names (`sub_<va>`) are unique across all
of them, and they share one dispatch table: a call through an import slot is
`RECOMP_ICALL(MEM32(slot))`, so once the host binds a slot to another
module's export, the call finds that module's lifted function.

* Every catalogued function is lifted (`--all` is the only mode so far), and
  branch and call targets the catalog missed are added round by round.
* Functions that install an MSVC C++ EH frame get a landing pad
  (tools/lift/eh32.py) at each place one of their catch blocks resumes.
* The C runtime is the system's msvcrt.dll, answered by the host (MSVC 6
  links it dynamically; it is not on the disc): its imports stay calls
  through the IAT, and `_setjmp3` gets a landing pad after each call.
* `cpuid` asks the host (jpog_cpuid), which decides what libmmd may use.

    python3 run_lift.py --work work/analysis --out work/gen
    python3 run_lift.py --work work/analysis --out work/gen --modules tkernel,trender
"""
import argparse
import filecmp
import hashlib
import json
import os
import shutil
import struct
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_TOOLS = os.path.join(os.environ.get('PCRECOMP', os.path.join(_HERE, '..', 'pcrecomp')), 'tools')
sys.path.insert(0, os.path.join(_TOOLS, 'lift'))
sys.path.insert(0, os.path.join(_TOOLS, 'pe'))
sys.path.insert(0, os.path.join(_HERE, 'tools', 'gen'))

import pefile                                              # noqa: E402
from capstone import Cs, CS_ARCH_X86, CS_MODE_32          # noqa: E402
import eh32                                                # noqa: E402
from generate import (EXTENT_REACH, find_splits, true_extent,  # noqa: E402
                      linear_disassemble_function, lift_function_linear, write_chunk)
from lift32 import Lifter                                  # noqa: E402
from modules import MODULES, ON_DEMAND                     # noqa: E402
from pe_analyze import analyze_pe, build_iat_map           # noqa: E402

TITLE = 'Jurassic Park: Operation Genesis'

# Exports whose body is the host's: module -> {export name: C function}. None
# yet: the C runtime is msvcrt.dll, the host's, not a lifted module.
HOOK_EXPORTS = {}

# setjmp, as a module imports it: each call gets a landing pad after it, and
# g_jpog_setjmp_resume set to that address just before (src/host/setjmp.c).
SETJMP_IMPORTS = (b'_setjmp3', b'_setjmp', b'setjmp')

# Functions per .c file, and no file over this many bytes of C (a function
# longer than it gets a file to itself): gcc holds a whole file in memory.
CHUNK = {}
MAX_FILE_BYTES = 8 << 20

# A lifted function this many lines long or more is compiled without
# optimisation (RECOMP_BIG_FN). Only the extreme: the game's long functions
# may be its hot ones.
BIG_FUNCTION_LINES = {}
BIG_FUNCTION_LINES_DEFAULT = 10000
HOT_FUNCTIONS = {}

# Remaster patches: C emitted after one instruction, by module (va -> C).
PATCHES = {
    'simjp': {
        0x007311A5: '{ extern void jpog_game_log_initterm(const char*, uint32_t, uint32_t); jpog_game_log_initterm("xi", 0x0083C5C4u, 0x0083C5C8u); }',
        0x007311D8: '{ extern void jpog_game_log_initterm(const char*, uint32_t, uint32_t); jpog_game_log_initterm("xc", 0x00835000u, 0x0083C5C0u); }',
        0x00484330: '{ extern void jpog_game_log_main(uint32_t); jpog_game_log_main(esp); }',
        0x0047A120: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(1, "ARootTask::ARootTask"); }',
        0x0047C5E0: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(2, "AllocateRenderInterface"); }',
        0x0047C7E0: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(2, "CreateRenderInterface"); }',
        0x0047CEA0: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(3, "CreateDisplayDevice"); }',
        0x0047CB80: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(4, "CreateARenderer"); }',
        0x0047CBB0: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(5, "CreateInputSystem"); }',
        0x0047D1A0: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(6, "CreateSoundSystem"); }',
        0x0047CBE0: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(7, "CreateGUISystem"); }',
        0x006D74B0: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(8, "AMoviePlayer::AMoviePlayer"); }',
        0x00484FF0: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(9, "AFrontEndController::AFrontEndController"); }',
        0x0048A550: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(9, "AFrontEndState::AFrontEndState"); }',
        0x0047CC00: '{ extern void jpog_game_milestone(int, const char*); jpog_game_milestone(10, "FinishFrontEndLoading"); }',
        0x0072FC86: '{ extern void jpog_game_on_update(void); jpog_game_on_update(); }',
        # AOptionLogic::EnumerateModes: skip the hardcoded 4:3 filter
        # (width != (height / 3) * 4) so widescreen resolutions appear in the
        # in-game Options -> Video -> Screen Resolution selector.
        0x00474618: 'edx = edi;',
        # ACamera::ConvertGuiScreenToRenderScreen / ConvertRenderScreenToGuiScreen:
        # match the centered 1:1 square-pixel 2D GUI transform in PGUITRDisplayContext
        # so 3D cursor picking and world-to-HUD projection stay pixel-aligned across
        # the full widescreen viewport.
        0x0050BDBD: '{ float _gw = *(float*)ADDR(esp + 0x0), _gh = *(float*)ADDR(esp + 0x4), _rw = *(float*)ADDR(esp + 0x8), _rh = *(float*)ADDR(esp + 0xC); if (_rh > 0.0f && _gh > 0.0f && _rw > _rh * (4.0f / 3.0f)) { float _sy = _rh / _gh, _cx = 0.5f * (_rw - _gw * _sy), _ix = *(float*)ADDR(MEM32(esp + 0x20)), _ox = _cx + _ix * _sy; if (_ox < 0.0f) _ox = 0.0f; if (_ox > _rw) _ox = _rw; *(float*)ADDR(ebx) = _ox; } }',
        0x0050BE2C: '{ float _gw = *(float*)ADDR(esp + 0x0), _gh = *(float*)ADDR(esp + 0x4), _rw = *(float*)ADDR(esp + 0x8), _rh = *(float*)ADDR(esp + 0xC); if (_rh > 0.0f && _gh > 0.0f && _rw > _rh * (4.0f / 3.0f)) { float _sy = _rh / _gh, _cx = 0.5f * (_rw - _gw * _sy), _ix = *(float*)ADDR(MEM32(esp + 0x20)); *(float*)ADDR(ebx) = (_ix - _cx) / _sy; } }',
    },
    'trender': {
        # TCameraViewportHandler::OnBeginRender (FOVMode == 0): preserve 4:3
        # vertical FOV (Hor+) on widescreen viewports (W/H > 4/3) instead of
        # Vert- cropping. Updates TRenderContext::PROJECTIONPARAMS so rendering,
        # frustum culling, and 3D cursor picking all stay in sync.
        0x0110EBFB: '{ float _w = *(float*)ADDR(esi + 0x20), _h = *(float*)ADDR(esi + 0x24); if (_h > 0.0f && _w > _h * (4.0f / 3.0f)) _ST(0) = (2.0 / 3.0) * (double)_h; }',
        # TRenderContext::SetViewportParameters: align partial 3D preview
        # sub-viewports (Build Menu / Dinopedia) with the centered 4:3 2D GUI.
        0x0110A955: '{ extern void jpog_ws_adjust_subviewport(float*, float*); jpog_ws_adjust_subviewport((float*)ADDR(ecx + 0x18), (float*)ADDR(ecx + 0x20)); }',
    },
    'pguirenderer': {
        # PGUITRDisplayContext::BeginScene: unstretch 2D menus/HUD on widescreen
        # by using square pixels (scaleX = scaleY) and centering the 4:3 GUI
        # horizontally using the actual viewport dimensions.
        0x01A01316: '{ extern void jpog_ws_gui_center_x(float*, float*, float); jpog_ws_gui_center_x((float*)ADDR(esp + 0x0), (float*)ADDR(esp + 0x8), *(float*)ADDR(esp + 0xC)); }',
    },
    'tgui': {
        # TGUIScreen::SetPointerPosition: allow the cursor to travel into the
        # widescreen left/right wings so the player can click and edge-scroll
        # anywhere across the full viewport.
        0x0141400D: '{ extern int32_t jpog_ws_clamp_gui_x(int32_t, int32_t, int32_t); eax = (uint32_t)jpog_ws_clamp_gui_x((int32_t)MEM32(esp + 0x18), (int32_t)(int16_t)MEM16(ecx + 0x70), (int32_t)(int16_t)MEM16(ecx + 0x72)); }',
    },
}

CPUID_LIFTED = 'CPUID(eax, ebx, ecx, edx);'
CPUID_HOST = '{ extern void jpog_cpuid(void); RECOMP_REGS_OUT(); jpog_cpuid(); RECOMP_REGS_IN(); }'


def apply_patches(body, patches):
    """Add each patch's C after the line that lifts its instruction."""
    for va, c in patches.items():
        tag = '/* 0x%08X:' % va
        k = body.find(tag)
        if k != -1:
            e = body.index('\n', k)
            body = body[:e + 1] + '    ' + c + '\n' + body[e + 1:]
    return body


def lifter_stamp():
    """What a lift depends on besides the game: the lifter and this file."""
    h = hashlib.sha1()
    for p in (os.path.join(_TOOLS, 'lift', n) for n in ('lift32.py', 'lift32_sse.py', 'generate.py', 'eh32.py')):
        h.update(open(p, 'rb').read().replace(b'\r\n', b'\n'))
    for p in (os.path.abspath(__file__), os.path.join(_HERE, 'tools', 'gen', 'modules.py')):
        h.update(open(p, 'rb').read().replace(b'\r\n', b'\n'))
    return h.hexdigest()[:16]


class Module:
    """One module's image, catalog and lift."""

    def __init__(self, work, name, file, base, stamp):
        self.name, self.base, self.stamp, self.file = name, base, stamp, file
        # SimJP.exe uses a patched binary (SecuROM calls restored)
        if name == 'simjp':
            self.path = os.path.join(work, name, 'SimJP.exe')
        else:
            self.path = os.path.join(work, name, os.path.basename(file))
        self.work = os.path.join(work, name)
        pe = pefile.PE(self.path)
        if pe.FILE_HEADER.TimeDateStamp != stamp or pe.OPTIONAL_HEADER.ImageBase != base:
            sys.exit(f'{self.path}: not the build at the base this project lifts (tools/gen/analyse.py)')
        self.image = pe.get_memory_mapped_image()
        self.exports = {}
        if hasattr(pe, 'DIRECTORY_ENTRY_EXPORT'):
            for e in pe.DIRECTORY_ENTRY_EXPORT.symbols:
                if e.name and e.address:
                    self.exports[e.name.decode()] = base + e.address
        self.entry = base + pe.OPTIONAL_HEADER.AddressOfEntryPoint
        # setjmp's import slots, and the thunks that jump through them
        # (`jmp dword ptr [slot]`, found by their bytes: D3DX's .text is
        # data and code mixed, where a sweep loses step).
        self.setjmp_slots = {imp.address for e in getattr(pe, 'DIRECTORY_ENTRY_IMPORT', [])
                             for imp in e.imports if imp.name in SETJMP_IMPORTS}
        self.setjmp_thunks = set()
        for slot in self.setjmp_slots:
            pat, at = b'\xff\x25' + struct.pack('<I', slot), 0
            while (at := self.image.find(pat, at)) >= 0:
                self.setjmp_thunks.add(base + at)
                at += 1
        info = analyze_pe(self.path)
        self.iat = build_iat_map(info)
        # SimJP.exe has a special code range (only .text, not .cms_t)
        code_range_path = os.path.join(self.work, 'code_range.json')
        if os.path.exists(code_range_path):
            with open(code_range_path) as f:
                code_range = json.load(f)
            self.cs, self.ce = code_range['code_start'], code_range['code_end']
        else:
            self.cs, self.ce = info.code_start, info.code_end
        self.code = self.image[self.cs - base:self.ce - base]

    def read(self, va, n):
        off = va - self.base
        return self.image[off:off + n] if 0 <= off and off + n <= len(self.image) else None

    def catalog(self):
        cat = json.load(open(os.path.join(self.work, 'functions.json')))
        byaddr = {f['address']: f for f in cat['functions'] if self.cs <= f['address'] < self.ce}
        want = set()
        for p in ('rtti_seeds.json', 'run_seeds.json'):
            path = os.path.join(self.work, p)
            if os.path.exists(path):
                want |= {e['address'] for e in json.load(open(path))
                         if self.cs <= e['address'] < self.ce and e['address'] not in byaddr}
        want |= {va for va in self.exports.values() if self.cs <= va < self.ce and va not in byaddr}
        known = sorted(set(byaddr) | want)
        nxt = {a: (known[i + 1] if i + 1 < len(known) else self.ce) for i, a in enumerate(known)}
        for a in want:
            byaddr[a] = {'address': a, 'end': min(nxt[a], a + 0x100), 'calls_to': [], 'entry_kind': 'start'}
        return byaddr, len(want)


def setjmp_call(m, i):
    """A call to setjmp: through one of its thunks, or its import slot."""
    t = i.get_branch_target()
    if t is not None:
        return t in m.setjmp_thunks
    return i.op_str.startswith('dword ptr [0x') and int(i.op_str[11:-1], 16) in m.setjmp_slots


def before(body, va, c):
    """Put c on a line of its own before the line that lifts va."""
    k = body.find('/* 0x%08X:' % va)
    if k < 0:
        raise ValueError('no line for 0x%08X to put %r before' % (va, c))
    start = body.rfind('\n', 0, k) + 1
    return body[:start] + '    ' + c + '\n' + body[start:]


def catches(m, head):
    """True if a handler stub pushed (or put in eax) in these instructions
    names a FuncInfo with try blocks. A frame without them (the
    frame-pointer-less `push -1; push handler` form MSVC uses when there is
    only unwinding to do) needs no landing pad: the runtime runs its unwind
    funclets from the guest's own data."""
    for i in head:
        if (i.mnemonic == 'push' and i.op_str.startswith('0x')) or \
                (i.mnemonic == 'mov' and i.op_str.startswith('eax, 0x')):
            fi = eh32.funcinfo(m.read, int(i.op_str.split()[-1], 16))
            if fi is not None and int.from_bytes(m.read(fi + 12, 4), 'little'):
                return True
    return False


def lift_module(m, out, idx, entries, log):
    """Lift one module into out/, chunk files from idx; returns (next idx, stats)."""
    byaddr, injected = m.catalog()
    hooks = {m.exports[n]: fn for n, fn in HOOK_EXPORTS.get(m.name, {}).items()}
    missing = set(HOOK_EXPORTS.get(m.name, {})) - set(m.exports)
    if missing:
        sys.exit(f'{m.name} has no export {", ".join(sorted(missing))} to hook')
    patches = PATCHES.get(m.name, {})
    log(f'[{m.name}] base=0x{m.base:08X} code=0x{m.cs:08X}-0x{m.ce:08X} IAT={len(m.iat)} '
        f'catalog={len(byaddr) - injected} seeds injected={injected}')

    md = Cs(CS_ARCH_X86, CS_MODE_32)
    md.detail = True
    lifter = Lifter(iat_map=m.iat, lifted=set(byaddr), precise_carry=True, precise_sbb=True)
    starts = {a for a in byaddr if byaddr[a].get('entry_kind') != 'alias'}
    splits = find_splits(md, m.code, m.cs, m.ce, starts)
    starts -= splits
    st = {'setjmp_sites': 0, 'lifted': 0, 'errors': 0, 'no_terminator': 0, 'eh_frames': 0, 'eh_pads': 0, 'eh_catch_no_pad': 0,
          'added': 0, 'cpuid': 0, 'hooks': 0, 'optnone': 0}
    chunk = []

    def flush(force=False):
        """At the end, every function in its file: files are named by the
        module and the 64 KB of its address space they hold, so a function
        found later changes only its own window's files, and a change in
        one module leaves every other's alone (a build recompiles only those)."""
        nonlocal chunk, idx
        if not force:
            return
        per = CHUNK.get(m.name, 400)
        windows = {}
        for item in sorted(chunk, key=lambda c: c[1]):
            windows.setdefault(item[1] >> 16, []).append(item)
        for w, items in sorted(windows.items()):
            # A file holds `per` functions, or MAX_FILE_BYTES of C, whichever
            # comes first: gcc holds a whole file in memory, and one of
            # D3DX's at 63 MB took gigabytes even unoptimised.
            groups, cur, size = [], [], 0
            for item in items:
                if cur and (len(cur) >= per or size + len(item[0]) > MAX_FILE_BYTES):
                    groups.append(cur)
                    cur, size = [], 0
                cur.append(item)
                size += len(item[0])
            if cur:
                groups.append(cur)
            for k, group in enumerate(groups):
                write_chunk(out, idx, group)
                os.replace(os.path.join(out, 'recomp_%04d.c' % idx),
                           os.path.join(out, 'recomp_%s_%04X_%d.c' % (m.name, w, k)))
                idx += 1
        chunk = []

    def lift_one(addr, end, reached):
        name = 'sub_%08X' % addr
        if addr in hooks:
            body = 'extern void %s(void);\nvoid %s(void) { %s(); }\n' % (hooks[addr], name, hooks[addr])
            st['hooks'] += 1
        else:
            try:
                lo = min(reached) if reached else addr
                insns, leaders = (linear_disassemble_function(md, m.code, m.cs, lo, end, reached=reached)
                                  if end > addr else ([], None))
                if leaders is not None:
                    leaders.add(addr)
                head = [i for i in insns if i.address >= addr]
                eh = eh32.resume_points(md, m.read, head)
                sj = [i for i in insns if i.mnemonic == 'call' and setjmp_call(m, i)]
                if sj:
                    eh = set(eh or ()) | {i.address + i.size for i in sj}
                    st['setjmp_sites'] += len(sj)
                if eh is not None:
                    st['eh_frames'] += 1
                    st['eh_pads'] += bool(eh)
                elif catches(m, head[:eh32.PROLOGUE_WINDOW]):
                    # Its FuncInfo has catch blocks, but eh32.py found no
                    # frame it can land in: a throw it catches stops the run.
                    st['eh_catch_no_pad'] += 1
                    log(f'[{m.name}] {name} catches, but has no landing pad')
                body = (lift_function_linear(lifter, name, insns, leaders, addr, eh_resume=eh) if insns
                        else 'void %s(void) { }\n' % name)
                body = apply_patches(body, {va: c for va, c in patches.items() if reached and va in reached})
                for i in sj:
                    body = before(body, i.address, 'g_jpog_setjmp_resume = 0x%08Xu;' % (i.address + i.size))
                if CPUID_LIFTED in body:
                    st['cpuid'] += body.count(CPUID_LIFTED)
                    body = body.replace(CPUID_LIFTED, CPUID_HOST)
            except Exception as e:                  # noqa: BLE001 -- counted, not hidden
                body = '/* ERROR %s: %s */\nvoid %s(void) { RECOMP_NOT_LIFTED(0x%08Xu); }\n' % (name, e, name, addr)
                st['errors'] += 1
                log(f'[{m.name}] error in {name}: {e}')
        if body.count('\n') >= BIG_FUNCTION_LINES.get(m.name, BIG_FUNCTION_LINES_DEFAULT) \
                and addr not in HOT_FUNCTIONS.get(m.name, ()):
            body = body.replace('void %s(void)' % name, 'RECOMP_BIG_FN void %s(void)' % name, 1)
            st['optnone'] += 1
        chunk.append((body, addr, name))
        entries.append((addr, name))
        st['lifted'] += 1
        flush()

    todo = sorted(byaddr)
    while todo:
        outside = set()
        for addr in todo:
            reached, behind, called = set(), set(), set()
            end, clean = true_extent(md, m.code, m.cs, addr, min(addr + EXTENT_REACH, m.ce), starts,
                                     reached=reached, behind=behind, called=called)
            outside |= {t for t in behind if t not in reached} | called
            st['no_terminator'] += not clean
            lift_one(addr, end, reached)
        todo = sorted(t for t in outside if m.cs <= t < m.ce and t not in byaddr)
        for t in todo:
            byaddr[t] = {'address': t, 'end': m.ce, 'calls_to': [], 'entry_kind': 'start'}
        st['added'] += len(todo)
    flush(force=True)
    return idx, st


def publish(new, out):
    """Make out hold what new does, replacing a file only if it differs."""
    os.makedirs(out, exist_ok=True)
    changed = 0
    have = set(os.listdir(new))
    for fn in os.listdir(out):
        if fn not in have:
            os.remove(os.path.join(out, fn))
            changed += 1
    for fn in sorted(have):
        src, dst = os.path.join(new, fn), os.path.join(out, fn)
        if os.path.exists(dst) and filecmp.cmp(src, dst, shallow=False):
            continue
        os.replace(src, dst)
        changed += 1
    shutil.rmtree(new)
    return changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--work', default=os.path.join(_HERE, 'work', 'analysis'),
                    help='the analysis (tools/gen/analyse.py): WORK/<module>/...')
    ap.add_argument('--out', default=os.path.join(_HERE, 'work', 'gen'))
    ap.add_argument('--modules', default=','.join(m[0] for m in MODULES),
                    help='comma-separated, of: %(default)s')
    ap.add_argument('--check', action='store_true',
                    help='exit 0 if the lift is current (this lifter, this driver), 1 if not')
    args = ap.parse_args()
    if args.check:
        try:
            sys.exit(0 if open(os.path.join(args.out, 'lift_stamp.txt')).read().strip() == lifter_stamp() else 1)
        except OSError:
            sys.exit(1)
    want = args.modules.split(',')
    mods = [Module(args.work, *m) for m in MODULES if m[0] in want]
    # Written to a fresh folder, then only the files whose bytes changed are
    # put in --out, so a build recompiles only them (a fix in one module
    # leaves the others' objects alone).
    final = args.out
    args.out = final.rstrip('/') + '.new'
    shutil.rmtree(args.out, ignore_errors=True)
    os.makedirs(args.out)
    t0 = time.time()
    entries, idx, stats = [], 0, {}

    def log(s):
        print(s, flush=True)
    for m in mods:
        t = time.time()
        idx, st = lift_module(m, args.out, idx, entries, log)
        st['seconds'] = round(time.time() - t)
        stats[m.name] = st
        log(f'[{m.name}] ' + ' '.join(f'{k}={v}' for k, v in st.items()))

    if len({a for a, _ in entries}) != len(entries):
        sys.exit('two modules lifted the same address: their bases overlap (tools/gen/modules.py)')
    with open(os.path.join(args.out, 'recomp_funcs.h'), 'w', newline='\n') as f:
        f.write('/* Jurassic Park: Operation Genesis - AUTO-GENERATED by run_lift.py */\n#pragma once\n'
                '#include <stdint.h>\n\n'
                'void recomp_not_lifted(uint32_t va);\n'
                '#define RECOMP_NOT_LIFTED(va) recomp_not_lifted(va)\n'
                'extern uint32_t g_jpog_setjmp_resume;   /* src/host/setjmp.c */\n\n'
                '/* A function too long to optimise in reasonable time and memory\n'
                ' * (BIG_FUNCTION_LINES): compiled as written, by clang or gcc. gcc\n'
                ' * ignores clang\'s optnone, and optimising D3DX\'s 445 of them ran a\n'
                ' * Steam Deck out of memory. */\n'
                '#if defined(__clang__)\n'
                '#define RECOMP_BIG_FN __attribute__((optnone, noinline))\n'
                '#elif defined(__GNUC__)\n'
                '#define RECOMP_BIG_FN __attribute__((optimize("O0"), noinline))\n'
                '#else\n'
                '#define RECOMP_BIG_FN\n'
                '#endif\n\n')
        for a, n in entries:
            f.write('void %s(void);\n' % n)
    with open(os.path.join(args.out, 'recomp_dispatch.c'), 'w', newline='\n') as f:
        f.write('/* Jurassic Park: Operation Genesis - AUTO-GENERATED by run_lift.py */\n'
                '#include "recomp_types.h"\n#include "recomp_funcs.h"\n\n'
                'const recomp_dispatch_entry_t recomp_dispatch_table[] = {\n')
        for a, n in sorted(entries):
            f.write('    { 0x%08Xu, %s },\n' % (a, n))
        f.write('};\nconst uint32_t recomp_dispatch_count = %d;\n' % len(entries))
    with open(os.path.join(args.out, 'recomp_target.h'), 'w', newline='\n') as f:
        f.write('/* Generated by run_lift.py: the modules this build runs. */\n#pragma once\n'
                '#define JPOG_TITLE "%s"\n' % TITLE)
        f.write('#define JPOG_MODULE_COUNT %d\n' % len(mods))
        f.write('/* file (in the game folder), base, entry, PE timestamp, loaded by the game\n'
                ' * (LoadLibrary) rather than at the start */\n#define JPOG_MODULES { \\\n')
        for m in mods:
            f.write('    { "%s", 0x%08Xu, 0x%08Xu, 0x%08Xu, %d }, \\\n'
                    % (m.file.replace('/', '\\\\'), m.base, m.entry, m.stamp, m.name in ON_DEMAND))
        f.write('}\n')
    lines = sum(sum(1 for _ in open(os.path.join(args.out, fn), encoding='utf-8', errors='replace'))
                for fn in os.listdir(args.out) if fn.endswith(('.c', '.h')))
    stats['total'] = {'functions': len(entries), 'files': idx, 'lines': lines,
                      'seconds': round(time.time() - t0)}
    json.dump(stats, open(os.path.join(args.work, 'lift_stats.json'), 'w'), indent=1)
    open(os.path.join(args.out, 'lift_stamp.txt'), 'w').write(lifter_stamp() + '\n')
    changed = publish(args.out, final)
    print(f'[*] {changed} of {len(os.listdir(final))} files changed in {final}')
    print('=' * 60)
    for name, st in stats.items():
        if name != 'total':
            print(f'  {name:8} lifted {st["lifted"]:6}  errors {st["errors"]}  no terminator {st["no_terminator"]}'
                  f'  EH frames with catches {st["eh_pads"]} (no landing pad: {st["eh_catch_no_pad"]})')
    print('  %s lines of C in %d files, %ds' % (format(lines, ','), idx, time.time() - t0))
    print('=' * 60)


if __name__ == '__main__':
    main()
