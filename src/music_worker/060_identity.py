# Identity: "do we already have this song?" (plan section 6) and the audio
# fingerprints that settle it. Fingerprints come from ffmpeg's built-in
# Chromaprint; a store's 30 s preview is slid along a full track and the lowest
# bit error rate (BER) wins.
import numpy as np

# A 30 s preview yields ~240 frames; fewer than this is too little to judge.
MIN_PREVIEW_FRAMES = 100
# One raw Chromaprint frame (default algorithm, as ffmpeg's muxer runs it): the
# audio is resampled to 11,025 Hz and frames start every 1,365 samples
# (4,096-sample windows, two thirds overlapped), about 123.8 ms.
FP_FRAME_MS = 1365 / 11025 * 1000
# Held songs' fingerprints by path, with the (size, mtime) they were read at:
# resolve() compares every candidate against the same few library files, and a
# full decode costs 1-3 s. About 7 KB each.
HELD_FP_MAX = 1000
_HELD_FP = {}
_HELD_FP_LOCK = threading.Lock()


def fingerprint(path):
    """Raw Chromaprint frames of an audio file (uint32 array)."""
    result = subprocess.run(['ffmpeg', '-v', 'error', '-i', path, '-ac', '2', '-ar', '44100',
                             '-f', 'chromaprint', '-fp_format', 'raw', '-'],
                            capture_output=True, timeout=600)
    if result.returncode:
        raise AcquireError('decode_failed', result.stderr.decode('utf-8', 'replace')[-300:])
    return np.frombuffer(result.stdout, dtype='<u4')


def held_fingerprint(path):
    """fingerprint() of a library file, decoded again only when it changed."""
    st = os.stat(path)
    stamp = (st.st_size, st.st_mtime_ns)
    with _HELD_FP_LOCK:
        entry = _HELD_FP.pop(path, None)
        if entry is not None and entry[0] == stamp:
            _HELD_FP[path] = entry
            return entry[1]
    frames = fingerprint(path)
    with _HELD_FP_LOCK:
        _HELD_FP[path] = (stamp, frames)
        while len(_HELD_FP) > HELD_FP_MAX:
            del _HELD_FP[next(iter(_HELD_FP))]
    return frames


def best_match(short, long):
    """(lowest bit error rate of `short` at any offset inside `long`, that
    offset in frames); (1.0, None) when they cannot overlap."""
    n = len(short)
    if n == 0 or len(long) < n:
        return 1.0, None
    windows = np.lib.stride_tricks.sliding_window_view(long, n)
    bits = np.bitwise_count(np.bitwise_xor(windows, short)).sum(axis=1, dtype=np.int64)
    offset = int(bits.argmin())
    return float(bits[offset]) / (32.0 * n), offset


def best_ber(short, long):
    """Lowest bit error rate of `short` at any offset inside `long` (1.0 = no overlap)."""
    return best_match(short, long)[0]


def frames_ms(frames):
    """Milliseconds from the start of the audio to a fingerprint frame offset."""
    return int(round(frames * FP_FRAME_MS))


def preview_fingerprint(url):
    """Fingerprint of a store preview, or None when there is none (no URL, a 404,
    too short). A failed fetch (SourceError) or decode (AcquireError) raises, so
    the job retries instead of skipping the fingerprint checks."""
    if not url:
        return None
    data = http_get('preview', url, as_json=False, allow_404=True, timeout=60, max_bytes=5 * 1024 * 1024)
    if data is None:
        return None
    os.makedirs(TMP_DIR, exist_ok=True)
    fd, path = tempfile.mkstemp(dir=TMP_DIR, suffix='.preview')
    try:
        with os.fdopen(fd, 'wb') as fp:
            fp.write(data)
        frames = fingerprint(path)
    finally:
        os.unlink(path)
    return frames if len(frames) >= MIN_PREVIEW_FRAMES else None


def resolve(card, preview_fp):
    """('have' | 'equivalent' | 'new', song_id).

    have:        the ISRC or Deezer id is already in the library.
    equivalent:  a held song with the same artist, base title and version, a
                 duration within 3 s and a matching fingerprint. Its ids are
                 recorded as aliases so the next lookup is a direct hit."""
    song_id = lib_find(isrc=card['isrc'], deezer_id=card['id'])
    if song_id:
        return 'have', song_id
    if preview_fp is None:
        return 'new', None
    for song_id, duration_ms, path in lib_songs_by_norm(card['norm_key']):
        if abs((duration_ms or 0) / 1000 - card['duration']) > 3 or not os.path.isfile(path):
            continue
        if best_ber(preview_fp, held_fingerprint(path)) < FP_MATCH_BER:
            lib_add_aliases(song_id, isrc=card['isrc'], deezer_id=card['id'])
            return 'equivalent', song_id
    return 'new', None
