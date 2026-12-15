#!/usr/bin/env python3
"""The stages a guest compiled, taken out of its console log into a directory: the seed of the stage cache for the next
system image (HM_CACHE_SEED, /hakios/share/hakios-metal-cache, which build-metal.py puts there).
A boot with boot-arg metal_cache_dump=1 writes every stage the plug-in compiles and keeps as lines
"HMSTAGE NAME PART/PARTS SUM BASE64" and a last "HMSTEND NAME BYTES SUM" (src/compiler.cpp, stageCacheDump; SUM an
FNV-1a, of "NAME PART/PARTS " and the chunk for a part, of the stage's bytes for the end). Only a part whose sum holds
is kept; a line another writer broke into is mended with the lines after it only when the mended line's sum then holds;
a stage is written as DIR/NAME only when its bytes have the end's size and sum and read as a stage file through to
their end. The same stage in several logs (or twice in one) is taken from whichever copy came through. Logs of a plug-in
before the sums ("HMSTAGE NAME PART/PARTS BASE64", 768-character chunks) are read as before, checked by the parse alone.
A stage of another build of the compiler has another first part of its name (stageCacheGeneration) and is never found,
so only those of the plug-in now in the image are worth keeping: --generation HEX keeps those alone.
  metal-cache-from-log.py [--generation HEX] [--stage-size N] OUT_DIR LOG...
"""
import argparse, base64, os, re, struct, sys

NAME = rb'(?P<name>[0-9a-f]{8}-[0-9a-f]{32}\.stage)'
LINE2 = re.compile(rb'HMSTAGE ' + NAME + rb' (?P<k>\d+)/(?P<n>\d+) (?P<sum>[0-9a-f]{8}) (?P<b64>[A-Za-z0-9+/=]*)')
LINE1 = re.compile(rb'HMSTAGE ' + NAME + rb' (?P<k>\d+)/(?P<n>\d+) (?P<b64>[A-Za-z0-9+/=]+)')
END = re.compile(rb'HMSTEND ' + NAME + rb' (?P<size>\d+) (?P<sum>[0-9a-f]{8})')
B64 = re.compile(rb'[A-Za-z0-9+/=]+')
CHUNK1 = 768        # the first format's chunk
MAGIC = 0x53434d48  # kCacheMagic, "HMCS"
STAGE_SIZE = 1656   # sizeof(Stage) (include/hakios-metal/render.hpp)


def fnv(data, h=2166136261):
    for b in data:
        h = ((h ^ b) * 16777619) & 0xffffffff
    return h


def parses(data, stage_size):
    """Whether DATA reads as stageCacheSave writes a stage, through to its last byte."""
    p = 0
    def u32():
        nonlocal p
        if p + 4 > len(data):
            raise ValueError
        v = struct.unpack_from('<I', data, p)[0]
        p += 4
        return v
    def skip(n):
        nonlocal p
        if n > len(data) - p:
            raise ValueError
        p += n
    def string():
        skip(u32())
    try:
        if u32() != MAGIC:
            return False
        skip(stage_size)
        skip(4 * u32())                      # words
        skip(4 * u32())                      # immediates
        for _ in range(u32()):               # resources
            skip(12 + 8); string(); skip(8)   # kind, index, sizeBytes; flags; typeName; argbuf set, offset
        if p > len(data):
            return False
        for _ in range(u32()):               # varyings
            string()
        samplers = u32()
        rest = p
        # sizeof(Sampler) is the plug-in's: any that reads the rest through to the end
        for size in range(0, 257, 4) if samplers else (0,):
            p = rest
            try:
                skip(samplers * (4 + size))
                u32(); u32(); string(); string()
                if p == len(data):
                    return True
            except ValueError:
                pass
        return False
    except ValueError:
        return False


def noise_of(lines):
    """The log's messages that are lines of their own (a space in them, no stage's), longest first: what another
    writer puts into the middle of a stage's line, cut out again by mend."""
    from collections import Counter
    count = Counter(l for l in lines if b' ' in l and b'HMST' not in l and 12 <= len(l) <= 400)
    # a message, not a chunk's piece with one run on: said more than once, and not starting with base64's run
    return sorted((l for l, n in count.items() if n >= 2 and not re.match(rb'[A-Za-z0-9+/=]{16}', l)), key=len, reverse=True)


def mend(lines, i, start, head, want, noise, window=16, most=512):
    """A part's line broken into: the log's text from its chunk's start on (line I from byte START), the next WINDOW
    lines run together, every message of NOISE in it cut out (again, while one is: one may be inside another), and the
    first prefix of base64 whose sum is WANT taken. (b64, whether found)"""
    h0 = fnv(head)
    # the simple break first: the chunk's rest alone on one of the next lines
    first = B64.match(lines[i], start)
    first = first.group(0) if first else b''
    for j in range(i + 1, min(i + 4, len(lines))):
        rest = lines[j]
        if rest and B64.fullmatch(rest):
            for cut in range(len(first), -1, -1):
                if fnv(rest, fnv(first[:cut], h0)) == want:
                    return first[:cut] + rest, True
    text = lines[i][start:] + b''.join(lines[i + 1:i + 1 + window])
    present = [n for n in noise if n in text]
    changed = True
    while changed and present:
        changed = False
        for n in present:
            if n in text:
                text = text.replace(n, b'')
                changed = True
    h = fnv(head)
    for j, c in enumerate(text[:most]):
        if not (48 <= c <= 57 or 65 <= c <= 90 or 97 <= c <= 122 or c in b'+/='):
            break
        h = ((h ^ c) * 16777619) & 0xffffffff
        if h == want:
            return text[:j + 1], True
    return b'', False


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--generation', help='keep the stages of this build of the compiler alone (the 8 hex digits names start with)')
    ap.add_argument('--stage-size', type=int, default=STAGE_SIZE, help='sizeof(Stage) of the plug-in (default %(default)s)')
    ap.add_argument('out')
    ap.add_argument('logs', nargs='+')
    args = ap.parse_args()
    gen = args.generation.lower() + '-' if args.generation else None

    parts = {}    # name -> {k: set of b64}
    total = {}
    ends = {}     # name -> set of (size, sum)
    seen = set()
    counts = dict(lines=0, bad_sum=0, mended=0, unmendable=0)
    for log in args.logs:
        with open(log, 'rb') as f:
            lines = [l.rstrip(b'\r') for l in f.read().split(b'\n')]
        noise = noise_of(lines)
        for i, line in enumerate(lines):
            m = END.search(line)
            if m:
                name = m['name'].decode()
                if not gen or name.startswith(gen):
                    ends.setdefault(name, set()).add((int(m['size']), int(m['sum'], 16)))
                    seen.add(name)
                continue
            m = LINE2.search(line)
            if m:
                name = m['name'].decode()
                if gen and not name.startswith(gen):
                    continue
                seen.add(name)
                counts['lines'] += 1
                k, n, want = int(m['k']), int(m['n']), int(m['sum'], 16)
                head = f'{name} {k}/{n} '.encode()
                b64 = m['b64']
                ok = fnv(b64, fnv(head)) == want
                if not ok:
                    counts['bad_sum'] += 1
                    b64, ok = mend(lines, i, m.end('sum') + 1, head, want, noise)
                    counts['mended' if ok else 'unmendable'] += 1
                if not ok:
                    continue
                total[name] = n
                parts.setdefault(name, {}).setdefault(k, set()).add(b64)
                continue
            m = LINE1.search(line)
            if m:   # the first format, no sums: mended by length, as before
                name = m['name'].decode()
                if gen and not name.startswith(gen):
                    continue
                seen.add(name)
                counts['lines'] += 1
                k, n, b64 = int(m['k']), int(m['n']), m['b64']
                rest = lines[i + 1] if i + 1 < len(lines) else b''
                if rest and B64.fullmatch(rest) and not LINE1.search(rest):
                    if k == n or len(rest) >= CHUNK1 or len(b64) < CHUNK1 - len(rest):
                        continue
                    b64 = b64[:CHUNK1 - len(rest)] + rest
                    counts['mended'] += 1
                total[name] = n
                parts.setdefault(name, {}).setdefault(k, set()).add(b64)

    os.makedirs(args.out, exist_ok=True)
    written = incomplete = bad = 0
    for name in sorted(parts):
        got, n = parts[name], total[name]
        if set(got) != set(range(1, n + 1)):
            incomplete += 1
            continue
        found = None
        # every copy of each part is a candidate; with sums there is one per part all but always
        combos = [[]]
        for k in range(1, n + 1):
            combos = [c + [b] for c in combos for b in sorted(got[k])][:64]
        for combo in combos:
            try:
                data = base64.b64decode(b''.join(combo), validate=True)
            except ValueError:
                continue
            if name in ends and (len(data), fnv(data)) not in ends[name]:
                continue
            if parses(data, args.stage_size):
                found = data
                break
        if found is None:
            bad += 1
            continue
        with open(os.path.join(args.out, name), 'wb') as f:
            f.write(found)
        written += 1
    generations = sorted({n.split('-')[0] for n in seen})
    print(f'metal-cache-from-log.py: {written} stages into {args.out}; {incomplete} with a part missing, {bad} unreadable; '
          f'{counts["lines"]} lines, {counts["bad_sum"]} with a wrong sum ({counts["mended"]} mended, '
          f'{counts["unmendable"]} not); generations {" ".join(generations) or "none"}')
    return 0 if written or not seen else 1


if __name__ == '__main__':
    sys.exit(main())
