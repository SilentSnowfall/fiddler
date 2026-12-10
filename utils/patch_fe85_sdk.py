#!/usr/bin/env python
"""Patch FiddlerBackendSDK.dll (FE 8.5.x):

1. BackendConfiguration guard setters: the ctor calls renamed methods that
   validate an argument and throw ArgumentException('Unexpected backend error.')
   before storing it. FE 8.5 rejects the mock endpoints there. Rewrite each
   guard to a plain setter (ldarg.0; ldarg.1; stfld <same field>; ret).
2. SignedResponseHelper.CollectAttribute: verifies response Signature headers
   against pinned Telerik public keys. Rewrite to always return true.

Usage:
  python utils/patch_fe85_sdk.py [--dry-run] [--restore] <FiddlerBackendSDK.dll>
"""
import argparse, os, struct, sys, shutil
import dnfile

TINY, FAT = 2, 3
LEN5 = {0x20,0x22,0x28,0x29,0x38,0x39,0x3A,0x3B,0x3C,0x3D,0x6E,0x6F,0x72,0x73,0x81,0x82,0x83,0x84,0x85,0x86,0x87,0x88,0x89,0x8A,0x8B,0x8C,0x8D,0x8E,0xDD,0xD0}
LEN2 = set(range(0x0C,0x0F)) | {0x1F} | set(range(0x31,0x38)) | {0x2B,0x2C,0x2D,0x2E}

def body(pe, raw, rva):
    off = pe.get_offset_from_rva(rva)
    data = raw[off:off+1024]
    b0 = data[0]
    if (b0 & 3) == TINY:
        return off, data[1:1+(b0>>2)]
    f, m, cs, lt = struct.unpack('<HHII', data[:12])
    return off, data[12:12+cs]

def method_body_info(pe, raw, rva):
    off = pe.get_offset_from_rva(rva)
    b0 = raw[off]
    if (b0 & 3) == TINY:
        return off, 1 + (b0 >> 2)
    return off, 12 + struct.unpack('<I', raw[off+4:off+8])[0]

def argument_ctor_tokens(pe):
    md = pe.net.mdtables
    toks = []
    for i, row in enumerate(md.MemberRef.rows, start=1):
        if str(row.Name) != '.ctor':
            continue
        cls = row.Class.row
        try:
            if cls is not None and str(cls.TypeName) == 'ArgumentException':
                toks.append(0x0A000000 | i)
        except Exception:
            pass
    return toks

def iter_calls(code):
    i = 0
    while i < len(code) - 4:
        op = code[i]
        if op == 0xFE:
            i += 2 if code[i+1] < 0x06 else 6
            continue
        if op in (0x28, 0x6F, 0x73):
            yield i, op, struct.unpack('<I', code[i+1:i+5])[0]
            i += 5
            continue
        if op in LEN5: i += 5
        elif op in LEN2: i += 2
        else: i += 1

def find_type(md, ns, name):
    for t in md.TypeDef:
        if str(t.TypeName) == name and str(t.TypeNamespace) == ns:
            return t
    return None

def patch_file(path, dry=False):
    raw = bytearray(open(path, 'rb').read())
    pe = dnfile.dnPE(data=bytes(raw))
    md = pe.net.mdtables
    changes = []

    bc = find_type(md, 'FiddlerBackendSDK', 'BackendConfiguration')
    if bc is None:
        print('BackendConfiguration not found; nothing to patch (unsupported or older version)')
        return
    ctor_rva = None
    for m in bc.MethodList:
        if m.row is not None and str(m.row.Name) == '.ctor':
            ctor_rva = m.row.Rva
            break
    if not ctor_rva:
        raise SystemExit('BackendConfiguration ctor not found')
    arg_toks = argument_ctor_tokens(pe)
    off, code = body(pe, bytes(raw), ctor_rva)
    seen = set()
    for il, op, tok in iter_calls(code):
        if op != 0x28 or (tok >> 24) != 0x06:
            continue
        idx = tok & 0xFFFFFF
        if idx in seen:
            continue
        callee = md.MethodDef.rows[idx-1]
        if not callee.Rva:
            continue
        coff, ccode = body(pe, bytes(raw), callee.Rva)
        has_argex = any(op == 0x73 and t in arg_toks for _, op, t in iter_calls(ccode))
        field = None
        j = 0
        while j < len(ccode) - 4:
            if ccode[j] == 0x7D:
                ftok = struct.unpack('<I', ccode[j+1:j+5])[0]
                if (ftok >> 24) == 0x04:
                    field = ftok
                    break
            j += 1
        if has_argex and field:
            seen.add(idx)
            newcode = bytes([0x02, 0x03, 0x7D]) + struct.pack('<I', field) + bytes([0x2A])
            newbody = bytes([(len(newcode) << 2) | TINY]) + newcode
            changes.append((str(callee.Name), coff, newbody))

    ca_rva = None
    for i, row in enumerate(md.MethodDef.rows, start=1):
        if str(row.Name) == 'CollectAttribute' and row.Rva:
            ca_rva = row.Rva
            break
    if ca_rva:
        coff, _ = body(pe, bytes(raw), ca_rva)
        changes.append(('CollectAttribute', coff, bytes([0x0A, 0x17, 0x2A])))
    else:
        print('WARN: CollectAttribute not found by name; signature bypass skipped')
    pe.close()

    print(f'{path}: {len(changes)} methods to patch')
    for name, off, nb in changes:
        print(f'  - {name} @ file 0x{off:x}: {bytes(raw[off:off+8]).hex()} -> {nb.hex()}')
    if dry:
        return
    bak = path + '.orig'
    if not os.path.exists(bak):
        shutil.copy2(path, bak)
        print(f'backup -> {bak}')
    for name, off, nb in changes:
        raw[off:off+len(nb)] = nb
    tmp = path + '.tmp'
    open(tmp, 'wb').write(raw)
    os.replace(tmp, path)
    print('PATCHED')

def restore_file(path):
    bak = path + '.orig'
    if os.path.exists(bak):
        shutil.copy2(bak, path)
        print(f'restored from {bak}')
    else:
        print('no backup found')

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--restore', action='store_true')
    ap.add_argument('dll')
    args = ap.parse_args()
    if args.restore:
        restore_file(args.dll)
    else:
        patch_file(args.dll, args.dry_run)

if __name__ == '__main__':
    main()