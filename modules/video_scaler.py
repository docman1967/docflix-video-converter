"""
Docflix Media Suite — Docflix Media Rescale

Standalone tool for batch resizing/scaling video files.
Supports CPU and GPU-accelerated scaling (NVIDIA NVENC,
Intel QSV, AMD VAAPI) with aspect ratio preservation.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from tkinter import ttk, messagebox

from .constants import VIDEO_EXTENSIONS, GPU_BACKENDS, VIDEO_CODEC_MAP
from .utils import scaled_geometry, scaled_minsize, ask_open_files, ask_directory


def _scaler_sub_codec(input_path, out_path):
    """Pick a `-c:s` value compatible with the OUTPUT container instead of a blanket copy.
    MKV can't hold mov_text (MP4's subtitle format) via copy — that made rescaling MP4 sources
    into .mkv fail (ffmpeg returned 218 / 'Function not implemented': the muxer rejected the
    subtitle stream and collapsed the whole pipeline). Fix: convert MP4 text subs to srt for
    MKV, use mov_text for MP4 output, and copy everything else (already-compatible or image
    subs). Returns a codec string, or None if the source has no subtitles (so -c:s is omitted)."""
    try:
        probe = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 's',
             '-show_entries', 'stream=codec_name', '-of', 'csv=p=0', input_path],
            capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception:
        return 'copy'
    codecs = [c.strip().lower() for c in probe.splitlines() if c.strip()]
    if not codecs:
        return None
    ext = os.path.splitext(out_path)[1].lower()
    IMAGE = {'hdmv_pgs_subtitle', 'pgssub', 'dvd_subtitle', 'dvdsub', 'xsub'}
    if ext in ('.mkv', '.webm'):
        if all(c in IMAGE for c in codecs):
            return 'copy'                       # image subs (PGS/VobSub) copy fine into MKV
        if any(c in ('mov_text', 'tx3g') for c in codecs):
            return 'srt'                        # MP4 text subs → MKV-native srt
        return 'copy'                           # srt/ass/ssa/webvtt copy fine into MKV
    if ext in ('.mp4', '.m4v', '.mov'):
        TEXT = {'subrip', 'srt', 'ass', 'ssa', 'webvtt', 'text', 'mov_text', 'tx3g'}
        if any(c in TEXT for c in codecs):
            return 'mov_text'                   # MP4's native text subtitle codec
        return 'copy'
    return 'copy'

try:
    from tkinterdnd2 import DND_FILES
    HAS_DND = True
except ImportError:
    HAS_DND = False


# ═══════════════════════════════════════════════════════════════════
# Constants
# ═══════════════════════════════════════════════════════════════════

RESOLUTION_PRESETS = [
    'Original',
    '2160p (4K)',
    '1440p (2K)',
    '1080p',
    '720p',
    '480p',
    'Custom',
]

RESOLUTION_MAP = {
    'Original':     None,
    '2160p (4K)':   (3840, 2160),
    '1440p (2K)':   (2560, 1440),
    '1080p':        (1920, 1080),
    '720p':         (1280, 720),
    '480p':         (854, 480),
}


# ═══════════════════════════════════════════════════════════════════
# ffprobe helpers
# ═══════════════════════════════════════════════════════════════════

def _probe_video_info(filepath):
    """Probe a video file and return (width, height, duration_secs, codec_name, hdr_format) or Nones.

    Uses a 1-frame decode to get the actual content dimensions (which may
    differ from container dimensions for letterboxed/cropped content).
    Falls back to ffprobe stream metadata if decode probe fails.
    hdr_format is a string like 'HDR10', 'HLG', 'DoVi', or '' for SDR.
    """
    width, height, duration, codec, hdr_format = None, None, None, None, ''

    # Get duration, codec, and HDR info from ffprobe (fast metadata read)
    try:
        cmd = [
            'ffprobe', '-v', 'quiet', '-print_format', 'json',
            '-show_format', '-show_streams', '-select_streams', 'v:0',
            filepath
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            data = json.loads(r.stdout)
            streams = data.get('streams', [])
            fmt = data.get('format', {})
            if streams:
                s = streams[0]
                width = s.get('width')
                height = s.get('height')
                codec = s.get('codec_name', '?')
                # Detect HDR from color transfer characteristics
                transfer = s.get('color_transfer', '')
                primaries = s.get('color_primaries', '')
                pix_fmt = s.get('pix_fmt', '')
                if transfer == 'smpte2084':
                    hdr_format = 'HDR10'
                elif transfer == 'arib-std-b67':
                    hdr_format = 'HLG'
                elif 'bt2020' in primaries and '10' in pix_fmt:
                    hdr_format = 'HDR'
            dur = fmt.get('duration')
            duration = float(dur) if dur else None
    except Exception:
        pass

    # Check for Dolby Vision via side data (overrides HDR10 label)
    if hdr_format:
        try:
            cmd_sd = [
                'ffprobe', '-v', 'quiet', '-print_format', 'json',
                '-select_streams', 'v:0', '-read_intervals', '%+#1',
                '-show_frames', '-show_entries',
                'frame=side_data_list', filepath
            ]
            r2 = subprocess.run(cmd_sd, capture_output=True, text=True, timeout=15)
            if r2.returncode == 0:
                sd_data = json.loads(r2.stdout)
                for frame in sd_data.get('frames', []):
                    for sd in frame.get('side_data_list', []):
                        sd_type = sd.get('side_data_type', '')
                        if 'Dolby Vision' in sd_type or 'DOVI' in sd_type:
                            hdr_format = 'DoVi'
                            break
        except Exception:
            pass

    # Decode 1 frame from mid-file to get actual content dimensions.
    # Some files have variable resolution (e.g. 1080p intro, 960p main content)
    # or H.264 SPS crop metadata. Seeking to 30% ensures we sample the main content.
    try:
        import tempfile
        seek_pos = int(duration * 0.3) if duration and duration > 60 else 10
        _tmpf = tempfile.NamedTemporaryFile(suffix='.png', delete=False)
        _tmpf.close()
        cmd = [
            'ffmpeg', '-y', '-ss', str(seek_pos),
            '-i', filepath, '-vframes', '1',
            '-update', '1', _tmpf.name
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode == 0 and os.path.isfile(_tmpf.name):
            # Read actual PNG dimensions
            with open(_tmpf.name, 'rb') as pf:
                header = pf.read(32)
                if len(header) >= 24 and header[:8] == b'\x89PNG\r\n\x1a\n':
                    import struct
                    pw = struct.unpack('>I', header[16:20])[0]
                    ph = struct.unpack('>I', header[20:24])[0]
                    if pw > 0 and ph > 0:
                        width = pw
                        height = ph
        try:
            os.remove(_tmpf.name)
        except OSError:
            pass
    except Exception:
        pass  # fall back to ffprobe dimensions

    return width, height, duration, codec, hdr_format


def _detect_gpu_backends_quick():
    """Quick GPU detection — check which encoders are available in ffmpeg."""
    backends = {}
    try:
        r = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'],
                          capture_output=True, text=True, timeout=10)
        output = r.stdout
        for bid, binfo in GPU_BACKENDS.items():
            for enc in binfo.get('detect_encoders', []):
                if enc in output:
                    backends[bid] = binfo['label']
                    break
    except Exception:
        pass
    return backends


_LIBPLACEBO_OK = None


def _libplacebo_available():
    """Can ffmpeg tone-map on the GPU (libplacebo over Vulkan)? Probed once with a tiny
    10-bit test clip, then cached. False → the CPU zscale/tonemap chain is used instead."""
    global _LIBPLACEBO_OK
    if _LIBPLACEBO_OK is None:
        try:
            r = subprocess.run(
                ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-init_hw_device', 'vulkan=vk',
                 '-filter_hw_device', 'vk', '-f', 'lavfi',
                 '-i', 'testsrc2=s=64x64:d=0.1,format=yuv420p10le',
                 '-vf', 'hwupload,libplacebo=format=yuv420p:colorspace=bt709,hwdownload,format=yuv420p',
                 '-f', 'null', '-'],
                capture_output=True, timeout=20)
            _LIBPLACEBO_OK = (r.returncode == 0)
        except Exception:
            _LIBPLACEBO_OK = False
    return _LIBPLACEBO_OK


def _libplacebo_tonemap_filter(target_w=None, target_h=None):
    """HDR → SDR (BT.709) tone map AND resize in one GPU pass. Frames come in on the GPU
    (Vulkan decode) and come back to system memory for the encoder. Also reads Dolby Vision
    RPU data when present. ~2.4x faster than the CPU chain on 4K HDR (S04E02, 2026-11-14)."""
    size = f'w={target_w}:h={target_h}:' if target_w and target_h else ''   # None = keep size
    return (f'libplacebo={size}colorspace=bt709:color_primaries=bt709:'
            'color_trc=bt709:range=tv:format=yuv420p:tonemapping=auto,'
            'hwdownload,format=yuv420p')


# ═══════════════════════════════════════════════════════════════════
# Scale filter builder
# ═══════════════════════════════════════════════════════════════════

def _build_scale_filter(target_w, target_h, backend_id=None):
    """Build the -vf scale filter string.

    Uses explicit target_w and target_h (pre-calculated from the actual
    decoded content dimensions to preserve aspect ratio correctly).
    Both must be even numbers.

    Returns the filter string or None if target_h is not set.
    """
    if target_h is None or target_h <= 0:
        return None

    # Ensure even dimensions (required by most codecs)
    if target_w and target_w % 2 != 0:
        target_w += 1
    if target_h % 2 != 0:
        target_h += 1

    if backend_id and backend_id in GPU_BACKENDS:
        backend = GPU_BACKENDS[backend_id]
        hwaccel_flags = backend.get('hwaccel', [])
        has_hw_output_fmt = '-hwaccel_output_format' in hwaccel_flags

        if has_hw_output_fmt:
            # GPU scale filter (QSV, VAAPI — frames on GPU)
            scale_name = backend['scale_filter'].split('=')[0]
            fmt = backend['scale_filter'].split('=', 1)[1] if '=' in backend['scale_filter'] else ''
            if fmt:
                return f"{scale_name}=w={target_w}:h={target_h}:{fmt}"
            else:
                return f"{scale_name}=w={target_w}:h={target_h}"
        else:
            # CPU scale filter (NVENC — frames in system memory)
            return f"scale={target_w}:{target_h}"
    else:
        return f"scale={target_w}:{target_h}"


# ═══════════════════════════════════════════════════════════════════
# Main tool window
# ═══════════════════════════════════════════════════════════════════

def open_video_scaler(app, initial_paths=None):
    """Open the Docflix Media Rescale tool window."""

    win = tk.Toplevel(app.root)
    win.withdraw()
    win.title("Docflix Media Rescale")
    geom_str = scaled_geometry(win, 1260, 780)
    win.geometry(geom_str)
    win.minsize(*scaled_minsize(win, 1150, 600))
    win.update_idletasks()
    try:
        import re as _re
        gm = _re.match(r'(\d+)x(\d+)', geom_str)
        dw = int(gm.group(1)) if gm else win.winfo_reqwidth()
        dh = int(gm.group(2)) if gm else win.winfo_reqheight()
        pw = app.root.winfo_width()
        ph = app.root.winfo_height()
        px = app.root.winfo_x()
        py = app.root.winfo_y()
        x = px + (pw - dw) // 2
        y = py + (ph - dh) // 2
        win.geometry(f'{dw}x{dh}+{max(0, x)}+{max(0, y)}')
    except Exception:
        pass
    win.deiconify()

    # ── State ──
    files = []          # list of dicts: path, name, width, height, duration, codec, target, status
    processing = [False]
    stop_flag = [False]
    current_proc = [None]  # legacy single-proc slot (kept for safety; unused by the pool)
    active_procs = set()   # all in-flight ffmpeg procs / AI jobs — parallel-safe
    procs_lock = threading.Lock()
    parallel_mode = [False]  # True while running >1 job across multiple GPUs

    def _reg_proc(p):
        with procs_lock:
            active_procs.add(p)

    def _unreg_proc(p):
        with procs_lock:
            active_procs.discard(p)

    def _set_overall(completed, total):
        """Drive the shared progress bar by OVERALL completion (parallel mode)."""
        pct = (completed / total * 100.0) if total else 0.0
        def _do():
            try:
                progress_var.set(min(100.0, pct))
                progress_label.configure(text=f"{completed}/{total} files done")
            except Exception:
                pass
        win.after(0, _do)

    # ── Load saved preferences ──
    _sp = getattr(app, '_scaler_prefs', {})

    # ── AI upscaler imports (ncnn-vulkan = universal default; torch = NVIDIA fast) ──
    from . import ai_upscaler
    from . import torch_upscaler

    # ── Options ──
    opt_resolution   = tk.StringVar(value=_sp.get('resolution', '1080p'))
    opt_custom_w     = tk.StringVar(value=_sp.get('custom_w', '1280'))
    opt_custom_h     = tk.StringVar(value=_sp.get('custom_h', '720'))
    opt_encoder      = tk.StringVar(value=_sp.get('encoder', 'cpu'))
    opt_codec        = tk.StringVar(value=_sp.get('codec', 'H.265 / HEVC'))
    opt_preset       = tk.StringVar(value=_sp.get('preset', 'medium'))
    opt_crf          = tk.StringVar(value=_sp.get('crf', '23'))
    opt_audio        = tk.StringVar(value=_sp.get('audio', 'copy'))
    opt_container    = tk.StringVar(value=_sp.get('container', '.mkv'))
    opt_output_mode  = tk.StringVar(value=_sp.get('output_mode', 'folder'))
    opt_output_folder = tk.StringVar(value=_sp.get('output_folder', ''))
    opt_hdr_to_sdr   = tk.BooleanVar(value=_sp.get('hdr_to_sdr', False))
    opt_upscale_method = tk.StringVar(value=_sp.get('upscale_method', 'Standard (ffmpeg)'))
    opt_ai_model     = tk.StringVar(value=_sp.get('ai_model', ai_upscaler.DEFAULT_MODEL))
    # Migrate an old/renamed saved model key to the current default so it stays valid.
    if opt_ai_model.get() not in ai_upscaler.MODELS:
        opt_ai_model.set(ai_upscaler.DEFAULT_MODEL)
    opt_ai_gpu       = tk.StringVar(value=_sp.get('ai_gpu', 'Auto (all GPUs)'))
    opt_ai_preview_start = tk.StringVar(value=_sp.get('ai_preview_start', '120'))
    opt_ai_tta       = tk.BooleanVar(value=_sp.get('ai_tta', False))
    opt_ai_strength  = tk.IntVar(value=_sp.get('ai_strength', 65))
    # Optional source pre-clean before AI upscale (Off/Light/Heavy) — deblock/denoise/deband
    # for rough old sources (e.g. 352x240 DivX cartoons) so the upscaler works on honest pixels
    # instead of sharpening the compression artifacts.
    opt_source_clean = tk.StringVar(value=_sp.get('source_clean', 'Off'))
    # Upscale engines. ncnn-vulkan is the universal fallback (any Vulkan GPU, zero deps).
    # The PyTorch/CUDA "fast" engine is offered ONLY when an NVIDIA GPU is present — on
    # any other host the selector never appears and the panel looks exactly as before.
    _ai_engines = ['ncnn-vulkan']
    if torch_upscaler.detect_gpus():
        _ai_engines.append('PyTorch (fast)')
    # Default to the FAST engine whenever it's actually usable and the user hasn't picked
    # one — so it never silently falls back to the slow ncnn path (the setting used to be
    # forgotten on launch, quietly costing ~4x speed). A saved preference always wins.
    _engine_default = _sp.get('ai_engine')
    if not _engine_default or _engine_default not in _ai_engines:
        _engine_default = ('PyTorch (fast)' if ('PyTorch (fast)' in _ai_engines
                                                and torch_upscaler.is_available()) else 'ncnn-vulkan')
    opt_ai_engine    = tk.StringVar(value=_engine_default)

    def _ai_is_torch():
        return opt_ai_engine.get().startswith('PyTorch')

    def _ai_installed():
        """Is the ACTIVE engine ready to run (for the selected model)?"""
        # torch-only models (e.g. APISR) have no ncnn .bin/.param — they can't run on ncnn.
        if ai_upscaler.MODELS.get(opt_ai_model.get(), {}).get('torch_only') and not _ai_is_torch():
            return False
        if _ai_is_torch():
            return torch_upscaler.is_available(opt_ai_model.get())
        return ai_upscaler.is_installed()

    def _ai_encoder_for(codec_name, cpu_gpu_encoder):
        """The video encoder to hand the active engine. The torch engine streams raw
        frames into NVENC, so it always needs an nvenc encoder for the chosen codec —
        regardless of whether the user's encoder pick was CPU or GPU."""
        if _ai_is_torch():
            return {'H.265 / HEVC': 'hevc_nvenc', 'H.264 / AVC': 'h264_nvenc',
                    'AV1': 'av1_nvenc'}.get(codec_name, 'hevc_nvenc')
        return cpu_gpu_encoder

    def _make_ai_job(**kw):
        """Construct an upscale job on the active engine (identical call surface)."""
        if _ai_is_torch():
            return torch_upscaler.TorchUpscaleJob(**kw)
        return ai_upscaler.AIUpscaleJob(**kw)

    def _apply_source_clean(src, mode, log):
        """Optional pre-clean run BEFORE the AI upscale: deblock -> light denoise -> deband.
        Written to a near-lossless H.264 temp (crf 12, yuv420p) so the torch engine's NVDEC
        GPU-decode still works (a lossless CPU codec would break the hardware stream); the tiny
        recompression is nothing next to the DivX artifacts being removed. Carries the source's
        audio + subtitles so nothing is lost downstream. Returns the temp path, or None on any
        failure (caller then just uses the original source). Denoise stays gentle even on
        'Heavy' — animation's flat cel colors smear if over-cleaned."""
        chains = {
            'Light': 'deblock=filter=weak:block=8,hqdn3d=1:1:2:2,gradfun=0.7:16',
            'Heavy': 'deblock=filter=strong:block=8,hqdn3d=3:2:3:3,gradfun=1.2:16',
        }
        vf = chains.get(mode)
        if not vf:
            return None
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix='docflix_clean_', suffix='.mkv')
            os.close(fd)
            log(f"  Pre-cleaning source ({mode}: deblock + denoise + deband)…", 'INFO')
            cmd = ['ffmpeg', '-y', '-i', src,
                   '-map', '0:v:0', '-map', '0:a?', '-map', '0:s?',
                   '-c:a', 'copy', '-c:s', 'copy',
                   '-c:v', 'libx264', '-crf', '12', '-preset', 'veryfast', '-pix_fmt', 'yuv420p',
                   '-vf', vf, tmp]
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
                return tmp
            log(f"  Pre-clean skipped (ffmpeg rc={r.returncode}) — using original source", 'WARNING')
        except Exception as e:
            log(f"  Pre-clean error ({e}) — using original source", 'WARNING')
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        return None

    # Real-ESRGAN GPU choices — label -> value accepted by ai_upscaler.normalize_gpu_ids()
    _ai_gpu_choices = {'Auto (all GPUs)': 'auto'}
    for _g in ai_upscaler.detect_gpus():
        _ai_gpu_choices[f"GPU {_g['index']}"] = str(_g['index'])
    _ai_gpu_choices['CPU (slow)'] = 'cpu'

    def _resolve_ai_gpu():
        """Selected GPU label -> value for AIUpscaleJob (defaults to 'auto')."""
        return _ai_gpu_choices.get(opt_ai_gpu.get(), 'auto')

    # Detect GPU backends
    gpu_backends = _detect_gpu_backends_quick()
    encoder_labels = ['CPU']
    encoder_ids = {'CPU': 'cpu'}
    for bid, label in gpu_backends.items():
        encoder_labels.append(label)
        encoder_ids[label] = bid

    # Default to first available GPU if no saved preference
    if not _sp.get('encoder') and gpu_backends:
        first_gpu_label = next(iter(gpu_backends.values()))
        opt_encoder.set(first_gpu_label)

    # ── Main layout ──
    main_frame = ttk.Frame(win, padding=8)
    main_frame.pack(fill='both', expand=True)
    main_frame.columnconfigure(0, weight=1)
    main_frame.rowconfigure(1, weight=1)   # file list
    main_frame.rowconfigure(4, weight=1)   # log

    # ── Toolbar ──
    toolbar = ttk.Frame(main_frame)
    toolbar.grid(row=0, column=0, sticky='ew', pady=(0, 4))

    def _add_files():
        paths = ask_open_files(
            parent=win, title="Select Video Files",
            filetypes=[("Video files", "*.mkv *.mp4 *.avi *.mov *.wmv *.flv *.webm *.ts *.m2ts *.mts"),
                       ("All files", "*.*")])
        if paths:
            _add_files_threaded(list(paths))

    def _add_folder():
        folder = ask_directory(parent=win, title="Select Folder")
        if folder:
            collected = []
            for root_dir, dirs, fnames in os.walk(folder):
                dirs[:] = [d for d in dirs if not d.startswith('.')]
                for fn in sorted(fnames):
                    if fn.startswith('.'):
                        continue
                    if Path(fn).suffix.lower() in VIDEO_EXTENSIONS:
                        collected.append(os.path.join(root_dir, fn))
            _add_files_threaded(collected, source_label=f"from {folder}")

    ttk.Button(toolbar, text="Add Files", command=_add_files).pack(side='left', padx=(0, 4))
    ttk.Button(toolbar, text="Add Folder", command=_add_folder).pack(side='left', padx=(0, 4))
    ttk.Button(toolbar, text="Clear", command=lambda: _clear_files()).pack(side='left', padx=(0, 12))

    process_btn = ttk.Button(toolbar, text="Process All", command=lambda: _start_processing())
    process_btn.pack(side='right', padx=(4, 0))
    stop_btn = ttk.Button(toolbar, text="Stop", command=lambda: _stop(), state='disabled')
    stop_btn.pack(side='right')

    # ── File list ──
    tree_frame = ttk.Frame(main_frame)
    tree_frame.grid(row=1, column=0, sticky='nsew', pady=(0, 4))
    tree_frame.columnconfigure(0, weight=1)
    tree_frame.rowconfigure(0, weight=1)

    tree = ttk.Treeview(tree_frame, columns=('source_res', 'target_res', 'size', 'status'),
                        show='headings', selectmode='extended')

    # ── Column sorting state ──
    _sort_col = [None]
    _sort_reverse = [False]
    _col_labels = {
        '#0': 'Filename', 'source_res': 'Source',
        'target_res': 'Target', 'size': 'Size', 'status': 'Status'
    }

    def _sort_by_column(col):
        if _sort_col[0] == col:
            _sort_reverse[0] = not _sort_reverse[0]
        else:
            _sort_col[0] = col
            _sort_reverse[0] = False

        def sort_key(f):
            if col == '#0':
                return f.get('name', '').lower()
            elif col == 'source_res':
                return (f.get('width') or 0) * (f.get('height') or 0)
            elif col == 'target_res':
                return (f.get('width') or 0) * (f.get('height') or 0)
            elif col == 'size':
                try:
                    return os.path.getsize(f['path'])
                except Exception:
                    return 0
            elif col == 'status':
                return f.get('status', '').lower()
            return ''

        files.sort(key=sort_key, reverse=_sort_reverse[0])
        _rebuild_tree()

        # Update headers with sort arrow
        arrow = ' ▼' if _sort_reverse[0] else ' ▲'
        for c, lbl in _col_labels.items():
            indicator = arrow if c == col else ''
            tree.heading(c, text=lbl + indicator)

    tree.heading('source_res', text='Source',  command=lambda: _sort_by_column('source_res'))
    tree.heading('target_res', text='Target',  command=lambda: _sort_by_column('target_res'))
    tree.heading('size', text='Size',          command=lambda: _sort_by_column('size'))
    tree.heading('status', text='Status',      command=lambda: _sort_by_column('status'))

    tree.column('source_res', width=130, minwidth=100)
    tree.column('target_res', width=100, minwidth=80)
    tree.column('size', width=80, minwidth=60)
    tree.column('status', width=100, minwidth=80)

    # Add filename as the tree item text via #0
    tree['displaycolumns'] = ('source_res', 'target_res', 'size', 'status')
    tree['show'] = ('tree', 'headings')
    tree.column('#0', width=300, minwidth=200)
    tree.heading('#0', text='Filename', command=lambda: _sort_by_column('#0'))

    tree_scroll = ttk.Scrollbar(tree_frame, orient='vertical', command=tree.yview)
    tree.configure(yscrollcommand=tree_scroll.set)
    tree.grid(row=0, column=0, sticky='nsew')
    tree_scroll.grid(row=0, column=1, sticky='ns')

    # ── Shift+Arrow multi-select ──
    def _shift_arrow(evt, direction):
        items = tree.get_children()
        if not items:
            return 'break'
        focus = tree.focus()
        if not focus:
            return 'break'
        idx = list(items).index(focus)
        new_idx = idx + direction
        if new_idx < 0 or new_idx >= len(items):
            return 'break'
        new_item = items[new_idx]
        tree.focus(new_item)
        tree.see(new_item)
        tree.selection_add(new_item)
        return 'break'

    tree.bind('<Shift-Up>',   lambda e: _shift_arrow(e, -1))
    tree.bind('<Shift-Down>', lambda e: _shift_arrow(e, 1))

    # ── Settings panel ──
    settings_frame = ttk.Frame(main_frame, padding=(0, 4))
    settings_frame.grid(row=2, column=0, sticky='ew', pady=(0, 4))

    # Two columns: encode/output settings (left) | the Upscale group (right, with a divider).
    # Both always visible; the divider sits where the left content ends.
    left_col = ttk.Frame(settings_frame)
    left_col.pack(side='left', fill='x', anchor='n')
    sep_v = ttk.Separator(settings_frame, orient='vertical')
    sep_v.pack(side='left', fill='y', padx=12)
    right_col = ttk.Frame(settings_frame)
    right_col.pack(side='left', fill='both', anchor='n')

    # Row 1: Resolution
    row1 = ttk.Frame(left_col)
    row1.pack(fill='x', pady=2)

    ttk.Label(row1, text="Resolution:").pack(side='left', padx=(0, 4))
    res_combo = ttk.Combobox(row1, textvariable=opt_resolution,
                              values=RESOLUTION_PRESETS, width=14, state='readonly')
    res_combo.pack(side='left', padx=(0, 6))

    custom_frame = ttk.Frame(row1)
    custom_w = ttk.Entry(custom_frame, textvariable=opt_custom_w, width=6)
    custom_w.pack(side='left')
    ttk.Label(custom_frame, text="x").pack(side='left', padx=2)
    custom_h = ttk.Entry(custom_frame, textvariable=opt_custom_h, width=6)
    custom_h.pack(side='left')

    def _on_res_change(event=None):
        if opt_resolution.get() == 'Custom':
            custom_frame.pack(side='left', padx=(0, 6))
        else:
            custom_frame.pack_forget()
        _update_targets()
    res_combo.bind('<<ComboboxSelected>>', _on_res_change)

    ttk.Separator(row1, orient='vertical').pack(side='left', fill='y', padx=8)

    ttk.Label(row1, text="Encoder:").pack(side='left', padx=(0, 2))
    enc_combo = ttk.Combobox(row1, textvariable=opt_encoder,
                              values=encoder_labels, width=16, state='readonly')
    # Don't override — opt_encoder already has the right default (GPU if available, CPU otherwise)
    enc_combo.pack(side='left', padx=(0, 6))

    preset_label = ttk.Label(row1, text="Preset:")
    preset_label.pack(side='left', padx=(0, 2))
    preset_combo = ttk.Combobox(row1, textvariable=opt_preset, width=10, state='readonly')
    preset_combo.pack(side='left')

    def _on_encoder_change(event=None):
        enc_label = opt_encoder.get()
        bid = encoder_ids.get(enc_label, 'cpu')
        codec_name = opt_codec.get()
        if bid == 'cpu':
            info = VIDEO_CODEC_MAP.get(codec_name, VIDEO_CODEC_MAP['H.265 / HEVC'])
            # Presets — show and populate for CPU
            preset_label.pack(side='left', padx=(0, 2))
            preset_combo.pack(side='left')
            preset_combo['values'] = info['cpu_presets']
            if opt_preset.get() not in info['cpu_presets']:
                opt_preset.set(info.get('cpu_preset_default', 'medium'))
            # Quality label
            crf_label.configure(text="CRF:")
        else:
            backend = GPU_BACKENDS.get(bid, {})
            presets = backend.get('presets', ())
            # Presets — hide if backend has none (e.g. VAAPI)
            if presets:
                preset_label.pack(side='left', padx=(0, 2))
                preset_combo.pack(side='left')
                preset_combo['values'] = presets
                if opt_preset.get() not in presets:
                    opt_preset.set(backend.get('preset_default', presets[0] if presets else ''))
            else:
                preset_label.pack_forget()
                preset_combo.pack_forget()
            # Quality label — use backend-appropriate name
            cq_flag = backend.get('cq_flag', '')
            if cq_flag == '-cq':
                crf_label.configure(text="CQ:")
            elif cq_flag == '-qp':
                crf_label.configure(text="QP:")
            elif cq_flag == '-global_quality':
                crf_label.configure(text="Quality:")
            else:
                crf_label.configure(text="CQ:")
    enc_combo.bind('<<ComboboxSelected>>', _on_encoder_change)

    # ── The Upscale group (right column): 3 compact rows, always visible. Controls
    #    gray out when the loaded media can't upscale, or when AI is switched off. ──
    # "Use AI upscaling" is the on/off master: unchecked = a plain ffmpeg rescale
    # (all AI controls grayed); checked = AI upscale. It drives opt_upscale_method,
    # which the rest of the code still reads ('Standard (ffmpeg)' / 'AI (Real-ESRGAN)').
    opt_ai_enabled = tk.BooleanVar(
        value=(opt_upscale_method.get() == 'AI (Real-ESRGAN)'))

    rowA = ttk.Frame(right_col)
    rowA.pack(fill='x', pady=1, anchor='w')
    ai_enable_check = ttk.Checkbutton(
        rowA, text="Use AI upscaling", variable=opt_ai_enabled,
        command=lambda: _on_ai_toggle())
    ai_enable_check.pack(side='left', padx=(0, 12))
    ai_model_label = ttk.Label(rowA, text="AI Model:")
    ai_model_label.pack(side='left', padx=(0, 4))
    ai_model_combo = ttk.Combobox(rowA, textvariable=opt_ai_model,
                                   values=list(ai_upscaler.MODELS.keys()),
                                   width=24, state='readonly')
    ai_model_combo.pack(side='left')

    rowB = ttk.Frame(right_col)
    rowB.pack(fill='x', pady=1, anchor='w')
    # Engine selector — shown only when the fast (NVIDIA) engine is also available.
    ai_engine_label = None
    ai_engine_combo = None
    if len(_ai_engines) > 1:
        ai_engine_label = ttk.Label(rowB, text="Engine:")
        ai_engine_label.pack(side='left', padx=(0, 4))
        ai_engine_combo = ttk.Combobox(rowB, textvariable=opt_ai_engine,
                                        values=_ai_engines, width=13, state='readonly')
        ai_engine_combo.pack(side='left', padx=(0, 10))
    ai_gpu_label = ttk.Label(rowB, text="GPU:")
    ai_gpu_label.pack(side='left', padx=(0, 4))
    ai_gpu_combo = ttk.Combobox(rowB, textvariable=opt_ai_gpu,
                                values=list(_ai_gpu_choices.keys()),
                                width=13, state='readonly')
    ai_gpu_combo.pack(side='left', padx=(0, 10))
    ai_strength_label = ttk.Label(rowB, text="Strength:")
    ai_strength_label.pack(side='left', padx=(0, 4))
    ai_strength_val = ttk.Label(rowB, text=f"{opt_ai_strength.get()}%", width=4)
    def _on_strength(v):
        try:
            opt_ai_strength.set(int(round(float(v))))
            ai_strength_val.configure(text=f"{opt_ai_strength.get()}%")
        except Exception:
            pass
    ai_strength_scale = ttk.Scale(rowB, from_=0, to=100, orient='horizontal',
                                  length=110, command=_on_strength)
    ai_strength_scale.set(opt_ai_strength.get())
    ai_strength_scale.pack(side='left', padx=(0, 4))
    ai_strength_val.pack(side='left')

    rowC = ttk.Frame(right_col)
    rowC.pack(fill='x', pady=1, anchor='w')
    ai_preview_btn = ttk.Button(rowC, text="👁 Preview 30s")
    ai_preview_btn.pack(side='left', padx=(0, 2))
    ttk.Label(rowC, text="@").pack(side='left')
    ai_preview_entry = ttk.Entry(rowC, textvariable=opt_ai_preview_start, width=4)
    ai_preview_entry.pack(side='left', padx=(2, 1))
    ttk.Label(rowC, text="s").pack(side='left', padx=(0, 10))
    ai_tta_check = ttk.Checkbutton(rowC, text="Max Quality", variable=opt_ai_tta)
    ai_tta_check.pack(side='left', padx=(0, 10))
    ai_status_var = tk.StringVar(value='')
    ai_status_label = ttk.Label(rowC, textvariable=ai_status_var, font=('', 9))
    ai_status_label.pack(side='left', padx=(0, 6))
    ai_download_btn = ttk.Button(rowC, text="Download Real-ESRGAN")

    rowD = ttk.Frame(right_col)
    rowD.pack(fill='x', pady=1, anchor='w')
    ai_clean_label = ttk.Label(rowD, text="Clean source:")
    ai_clean_label.pack(side='left', padx=(0, 4))
    ai_clean_combo = ttk.Combobox(rowD, textvariable=opt_source_clean,
                                  values=['Off', 'Light', 'Heavy'], width=8, state='readonly')
    ai_clean_combo.pack(side='left', padx=(0, 8))
    ttk.Label(rowD, text="deblock + denoise for rough/old sources (runs before upscale)",
              font=('', 8)).pack(side='left')

    def _set_ai_enabled(on):
        """Enable/gray the AI-specific controls together."""
        combos = [ai_model_combo, ai_gpu_combo, ai_clean_combo]
        if ai_engine_combo is not None:
            combos.append(ai_engine_combo)
        for c in combos:
            c.configure(state='readonly' if on else 'disabled')
        for w in (ai_strength_scale, ai_preview_btn, ai_preview_entry, ai_tta_check):
            w.configure(state='normal' if on else 'disabled')
        # "Max Quality" (TTA) is a ncnn-only feature — grayed on the torch engine.
        if on and _ai_is_torch():
            ai_tta_check.configure(state='disabled')
        labels = [ai_model_label, ai_gpu_label, ai_strength_label, ai_status_label, ai_clean_label]
        if ai_engine_label is not None:
            labels.append(ai_engine_label)
        for lb in labels:
            try:
                lb.state(['!disabled'] if on else ['disabled'])
            except Exception:
                pass

    def _update_ai_status():
        """Update AI status label + install-button text/visibility for the active engine."""
        if _ai_is_torch():
            st = torch_upscaler.engine_status()
            have_model = torch_upscaler.models_present(opt_ai_model.get())
            ai_download_btn.configure(text="Install Fast Engine")
            if st['ready'] and have_model:
                ai_status_var.set("✓ Fast engine ready")
                ai_status_label.configure(foreground='green')
                ai_download_btn.pack_forget()
            else:
                missing = list(st['missing'])
                if not have_model and 'model weights' not in missing:
                    missing.append('model weights')
                # No NVIDIA runtime at all = red (install can't fix a missing GPU);
                # just weights/venv = orange (one click fixes it).
                blocked = (not st['python']) or (not st['gpus'])
                ai_status_var.set("Fast engine — needs: " + (', '.join(missing) or 'setup'))
                ai_status_label.configure(foreground='red' if blocked else 'orange')
                ai_download_btn.pack(side='left', padx=(0, 4))
        else:
            # torch-only model (e.g. APISR) selected on the ncnn engine — guide to switch.
            if ai_upscaler.MODELS.get(opt_ai_model.get(), {}).get('torch_only'):
                ai_status_var.set("APISR needs the PyTorch engine — switch Engine")
                ai_status_label.configure(foreground='orange')
                ai_download_btn.pack_forget()
                return
            ai_download_btn.configure(text="Download Real-ESRGAN")
            if ai_upscaler.is_installed():
                ver = ai_upscaler.get_version() or ''
                ai_status_var.set(f"✓ Installed ({ver})" if ver else "✓ Installed")
                ai_status_label.configure(foreground='green')
                ai_download_btn.pack_forget()
            else:
                ai_status_var.set("Not installed")
                ai_status_label.configure(foreground='red')
                ai_download_btn.pack(side='left', padx=(0, 4))

    def _install_engine():
        """Install the ACTIVE engine (ncnn download, or the torch venv+weights) in a
        background thread. Both stream progress to the bar and messages to the log."""
        is_torch = _ai_is_torch()
        ai_download_btn.configure(state='disabled',
                                  text="Installing…" if is_torch else "Downloading...")
        prog = lambda p, s: win.after(0, lambda p=p, s=s: _update_progress(p, s))
        log = lambda m, l='INFO': win.after(0, lambda m=m, l=l: _log(f"  [AI] {m}", l))

        def _worker():
            try:
                if is_torch:
                    torch_upscaler.install(model_names=[opt_ai_model.get()],
                                           progress_callback=prog, log_callback=log)
                    torch_upscaler.find_torch_python(force=True)   # re-probe after install
                    done_msg = "Fast engine ready!"
                else:
                    ai_upscaler.download_and_install(progress_callback=prog,
                                                     log_callback=log)
                    done_msg = "Real-ESRGAN installed successfully!"
                win.after(0, lambda: (
                    ai_download_btn.configure(state='normal'),
                    _update_ai_status(),
                    _reset_progress(),
                    _log(done_msg, 'SUCCESS'),
                ))
            except Exception as e:
                win.after(0, lambda e=e: (
                    _log(f"Install failed: {e}", 'ERROR'),
                    ai_download_btn.configure(state='normal'),
                    _update_ai_status(),
                    _reset_progress(),
                ))

        threading.Thread(target=_worker, daemon=True).start()

    ai_download_btn.configure(command=_install_engine)

    _preview_job = [None]  # holds the running preview AIUpscaleJob (or None)

    def _cancel_preview():
        job = _preview_job[0]
        if job is not None:
            _log("Cancelling preview…", 'INFO')
            job.cancel()

    def _preview_selected():
        """Generate a quick 30s side-by-side (original | AI-upscaled) preview of
        the selected file using the CURRENT AI settings, then open it."""
        if not _ai_installed():
            _log("Selected engine isn't ready — use the Install button first.", 'ERROR')
            return
        if not files:
            _log("Add a file first, then Preview.", 'ERROR')
            return
        items = list(tree.get_children())
        focus = tree.focus()
        idx = items.index(focus) if focus in items else 0
        f = files[idx]

        target = _get_target(f)
        target_h = target[1] if target else None

        # Encoder — mirror the full AI job build
        bid = encoder_ids.get(opt_encoder.get(), 'cpu')
        codec_name = opt_codec.get()
        codec_info = VIDEO_CODEC_MAP.get(codec_name, VIDEO_CODEC_MAP['H.265 / HEVC'])
        if bid == 'cpu':
            video_enc = codec_info['cpu_encoder']
        else:
            video_enc = (GPU_BACKENDS.get(bid, {}).get('encoders', {}).get(codec_name)
                         or codec_info['cpu_encoder'])
        video_enc = _ai_encoder_for(codec_name, video_enc)  # torch → nvenc for this codec

        try:
            start = float(opt_ai_preview_start.get())
        except (ValueError, TypeError):
            start = 120.0

        out_path = os.path.join(tempfile.gettempdir(),
                                f"docflix_preview_{Path(f['path']).stem}.mkv")

        ai_preview_btn.configure(text="✖ Cancel", command=_cancel_preview)
        _log(f"Preview: {f['name']} — 30s @ {start:.0f}s "
             f"({opt_ai_model.get()}, GPU={_resolve_ai_gpu()})", 'INFO')

        def _worker():
            ok = False
            was_cancelled = False
            try:
                job = _make_ai_job(
                    input_path=f['path'], output_path=out_path,
                    model_name=opt_ai_model.get(), target_height=target_h,
                    video_encoder=video_enc, crf=opt_crf.get(),
                    preset=opt_preset.get(), audio_codec=opt_audio.get(),
                    gpu_id=_resolve_ai_gpu(),
                    tta=opt_ai_tta.get(),
                    strength=opt_ai_strength.get(),
                    log_callback=lambda m, l: win.after(
                        0, lambda m=m, l=l: _log(f"  [preview] {m}", l)),
                    progress_callback=lambda p, s: win.after(
                        0, lambda p=p, s=s: _update_progress(p, f"Preview: {s}")),
                )
                _preview_job[0] = job
                ok = job.run_preview(start=start, duration=30.0)
                was_cancelled = job._cancelled
            except Exception as e:
                win.after(0, lambda e=e: _log(f"Preview error: {e}", 'ERROR'))
            finally:
                _preview_job[0] = None

            def _done():
                ai_preview_btn.configure(text="👁 Preview 30s", command=_preview_selected)
                _reset_progress()
                if ok and os.path.isfile(out_path):
                    _log(f"Preview ready → {out_path} (opening…)", 'SUCCESS')
                    try:
                        subprocess.Popen(['xdg-open', out_path],
                                         stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
                    except Exception:
                        _log("(Couldn't auto-open; file is at the path above.)", 'INFO')
                elif was_cancelled:
                    _log("Preview cancelled.", 'INFO')
                else:
                    _log("Preview failed — see the log above.", 'ERROR')
            win.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    ai_preview_btn.configure(command=_preview_selected)

    def _on_method_change(*args):
        """Gray the AI-specific controls unless AI upscaling is switched on."""
        is_ai = opt_upscale_method.get() == 'AI (Real-ESRGAN)'
        _set_ai_enabled(is_ai)
        if is_ai:
            _update_ai_status()
            # Use lower CRF for AI upscale (more detail to preserve)
            if opt_crf.get() in ('23', '28'):
                opt_crf.set('18')

    def _on_ai_toggle():
        """The 'Use AI upscaling' checkbox — the master AI on/off switch."""
        opt_upscale_method.set('AI (Real-ESRGAN)' if opt_ai_enabled.get()
                               else 'Standard (ffmpeg)')
        _on_method_change()

    def _on_engine_change(*_a):
        """Re-gray controls (TTA is ncnn-only) and refresh the install/status line."""
        is_ai = opt_upscale_method.get() == 'AI (Real-ESRGAN)'
        _set_ai_enabled(is_ai)
        _update_ai_status()

    if ai_engine_combo is not None:
        ai_engine_combo.bind('<<ComboboxSelected>>', _on_engine_change)
    # Torch readiness is per-model (weights downloaded or not) — refresh on model change.
    ai_model_combo.bind('<<ComboboxSelected>>', lambda _e: _update_ai_status())

    def _check_show_method_row():
        """The Upscale column is always visible; enable AI whenever a target resolution is set —
        not only for a size INCREASE. Same-res (1080->1080) or a downscale is a valid AI *clean-up*
        pass: the model still runs (denoise/restore), then scales to the target. (2026-07-28)"""
        any_target = any(_get_target(f) is not None for f in files) if files else False
        ai_enable_check.configure(state='normal' if any_target else 'disabled')
        if any_target:
            _on_method_change()
        else:
            _set_ai_enabled(False)

    # Row 2: Codec, CRF, Audio, Container, Output
    row2 = ttk.Frame(left_col)
    row2.pack(fill='x', pady=2)

    ttk.Label(row2, text="Codec:").pack(side='left', padx=(0, 2))
    codec_combo = ttk.Combobox(row2, textvariable=opt_codec,
                                values=['H.265 / HEVC', 'H.264 / AVC', 'AV1'],
                                width=14, state='readonly')
    codec_combo.pack(side='left', padx=(0, 6))
    codec_combo.bind('<<ComboboxSelected>>', _on_encoder_change)

    crf_label = ttk.Label(row2, text="CRF:")
    crf_label.pack(side='left', padx=(0, 2))
    crf_entry = ttk.Entry(row2, textvariable=opt_crf, width=4)
    crf_entry.pack(side='left', padx=(0, 6))

    ttk.Label(row2, text="Audio:").pack(side='left', padx=(0, 2))
    ttk.Combobox(row2, textvariable=opt_audio,
                 values=['copy', 'aac', 'ac3', 'eac3', 'mp3', 'opus', 'flac'],
                 width=6, state='readonly').pack(side='left', padx=(0, 6))

    ttk.Label(row2, text="Container:").pack(side='left', padx=(0, 2))
    ttk.Combobox(row2, textvariable=opt_container,
                 values=['.mkv', '.mp4'], width=5, state='readonly').pack(side='left', padx=(0, 6))

    ttk.Separator(row2, orient='vertical').pack(side='left', fill='y', padx=8)
    ttk.Checkbutton(row2, text="Convert HDR → SDR",
                    variable=opt_hdr_to_sdr).pack(side='left', padx=(0, 6))

    # Row 3: Output
    row3 = ttk.Frame(left_col)
    row3.pack(fill='x', pady=2)

    ttk.Label(row3, text="Output:").pack(side='left', padx=(0, 4))
    ttk.Radiobutton(row3, text="Replace in-place", variable=opt_output_mode,
                    value='inplace').pack(side='left', padx=(0, 4))
    ttk.Radiobutton(row3, text="Save to folder:", variable=opt_output_mode,
                    value='folder').pack(side='left', padx=(0, 4))
    out_entry = ttk.Entry(row3, textvariable=opt_output_folder, width=24)
    out_entry.pack(side='left', padx=(0, 4))
    ttk.Button(row3, text="Browse...",
               command=lambda: opt_output_folder.set(
                   ask_directory(parent=win, title="Select Output Folder")
                   or opt_output_folder.get())).pack(side='left')

    # Initialize presets
    _on_encoder_change()
    # Gray the Upscale panel on open until upscale-able media is loaded
    _check_show_method_row()

    # ── Progress bar + status ──
    progress_frame = ttk.Frame(main_frame)
    progress_frame.grid(row=3, column=0, sticky='ew', pady=(0, 4))
    progress_frame.columnconfigure(0, weight=1)

    progress_var = tk.DoubleVar(value=0.0)
    progress_bar = ttk.Progressbar(progress_frame, variable=progress_var,
                                    maximum=100, mode='determinate')
    progress_bar.grid(row=0, column=0, columnspan=2, sticky='ew')

    # Status text on its own full-width row, left-aligned — never truncates and
    # grows with the window (was width=40/anchor='e' in a fixed column).
    progress_label = ttk.Label(progress_frame, text="", anchor='w')
    progress_label.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(2, 0))

    # ── Log panel ──
    log_frame = ttk.Frame(main_frame)
    log_frame.grid(row=4, column=0, sticky='nsew', pady=(0, 4))
    log_frame.columnconfigure(0, weight=1)
    log_frame.rowconfigure(0, weight=1)

    log_text = tk.Text(log_frame, height=6, wrap='word', font=('Consolas', 9),
                       bg='#1e1e2e', fg='#d4d4d4', borderwidth=1, relief='sunken')
    log_scroll = ttk.Scrollbar(log_frame, orient='vertical', command=log_text.yview)
    log_text.configure(yscrollcommand=log_scroll.set, state='disabled')
    log_text.grid(row=0, column=0, sticky='nsew')
    log_scroll.grid(row=0, column=1, sticky='ns')

    # Log tag colors
    log_text.tag_configure('INFO', foreground='#d4d4d4')
    log_text.tag_configure('SUCCESS', foreground='#66bb6a')
    log_text.tag_configure('WARNING', foreground='#ffa726')
    log_text.tag_configure('ERROR', foreground='#ef5350')

    # ── Close button ──
    close_frame = ttk.Frame(main_frame)
    close_frame.grid(row=5, column=0, sticky='e', pady=(0, 0))

    def _save_scaler_prefs():
        """Save Docflix Media Rescale settings to preferences."""
        sp = {
            'resolution':    opt_resolution.get(),
            'custom_w':      opt_custom_w.get(),
            'custom_h':      opt_custom_h.get(),
            'encoder':       opt_encoder.get(),
            'codec':         opt_codec.get(),
            'preset':        opt_preset.get(),
            'crf':           opt_crf.get(),
            'audio':         opt_audio.get(),
            'container':     opt_container.get(),
            'output_mode':   opt_output_mode.get(),
            'output_folder': opt_output_folder.get(),
            'hdr_to_sdr':    opt_hdr_to_sdr.get(),
            'upscale_method': opt_upscale_method.get(),
            'ai_model':      opt_ai_model.get(),
            'ai_gpu':        opt_ai_gpu.get(),
            'ai_preview_start': opt_ai_preview_start.get(),
            'ai_tta':        opt_ai_tta.get(),
            'ai_strength':   opt_ai_strength.get(),
            'ai_engine':     opt_ai_engine.get(),
            'source_clean':  opt_source_clean.get(),
        }
        app._scaler_prefs = sp
        try:
            prefs_path = getattr(app, '_prefs_path', None)
            if prefs_path:
                if isinstance(prefs_path, str):
                    p = Path(prefs_path)
                else:
                    p = prefs_path() if callable(prefs_path) else Path(str(prefs_path))
                if p.exists():
                    prefs = json.loads(p.read_text())
                else:
                    prefs = {}
                prefs['video_scaler'] = sp
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(prefs, indent=2))
        except Exception:
            pass

    def _close():
        _save_scaler_prefs()
        win.destroy()
        if getattr(app, '_standalone_mode', False):
            app.root.destroy()
    ttk.Button(close_frame, text="Close", command=_close).pack(side='right')
    win.protocol('WM_DELETE_WINDOW', _close)

    # ═══════════════════════════════════════════════════════════════
    # Helper functions
    # ═══════════════════════════════════════════════════════════════

    def _log(msg, level='INFO'):
        def _do():
            log_text.configure(state='normal')
            log_text.insert('end', msg + '\n', level)
            log_text.see('end')
            log_text.configure(state='disabled')
        if threading.current_thread() is threading.main_thread():
            _do()
        else:
            win.after(0, _do)

    _scanning = [False]  # mutable flag to prevent overlapping scans

    def _add_one_file(filepath):
        """Add a single file to the list (called from any thread)."""
        # Skip duplicates
        for f in files:
            if f['path'] == filepath:
                return False
        if Path(filepath).suffix.lower() not in VIDEO_EXTENSIONS:
            return False

        w, h, dur, codec, hdr_fmt = _probe_video_info(filepath)
        size_bytes = os.path.getsize(filepath) if os.path.isfile(filepath) else 0
        if size_bytes >= 1_073_741_824:
            size_str = f"{size_bytes / 1_073_741_824:.1f} GB"
        else:
            size_str = f"{size_bytes / 1_048_576:.0f} MB"

        files.append({
            'path': filepath,
            'name': os.path.basename(filepath),
            'width': w,
            'height': h,
            'duration': dur,
            'codec': codec,
            'hdr': hdr_fmt,
            'size_str': size_str,
            'status': '',
        })
        return True

    def _add_files_threaded(file_paths, source_label=""):
        """Probe and add files in a background thread with progress feedback."""
        if _scanning[0]:
            _log("Scan already in progress — please wait", 'WARNING')
            return
        _scanning[0] = True
        total = len(file_paths)
        if total == 0:
            _scanning[0] = False
            return

        def _worker():
            added = 0
            import time
            t0 = time.monotonic()
            for i, p in enumerate(file_paths):
                pct = (i / total) * 100
                elapsed = time.monotonic() - t0
                if i > 0:
                    per_file = elapsed / i
                    eta = per_file * (total - i)
                    eta_str = f"Scanning {i + 1}/{total} — ETA {int(eta)}s"
                else:
                    eta_str = f"Scanning 1/{total}…"
                _update_progress(pct, eta_str)
                if _add_one_file(p):
                    added += 1
            elapsed = time.monotonic() - t0
            label = f" {source_label}" if source_label else ""
            _log(f"Added {added} file(s){label} in {elapsed:.1f}s", 'INFO')
            def _finish():
                _rebuild_tree()
                _reset_progress()
                _scanning[0] = False
            win.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _get_target(f):
        """Get target (width, nominal_height) for a file, or None for Original. A per-file
        width override (double-click) wins; the height is width-locked downstream from aspect."""
        ovr = f.get('target_width_override')
        if ovr:
            try:
                return (int(ovr), 0)          # width-lock; 0 = compute height from source aspect
            except (ValueError, TypeError):
                pass
        res = opt_resolution.get()
        if res == 'Original':
            return None
        if res == 'Custom':
            try:
                tw = int(opt_custom_w.get())
                th = int(opt_custom_h.get())
                return (tw, th)
            except ValueError:
                return None
        dims = RESOLUTION_MAP.get(res)
        return dims

    def _target_str(f):
        """Get display string for target resolution."""
        target = _get_target(f)
        if target is None:
            return 'Original'
        tw, _ = target
        if tw % 2 != 0:
            tw += 1
        src_w, src_h = f.get('width'), f.get('height')
        # WIDTH-LOCK: height follows the source aspect ratio
        if src_w and src_h and src_w > 0:
            actual_h = int(round(src_h * tw / src_w))
            if actual_h % 2 != 0:
                actual_h += 1
            return f"{tw}x{actual_h}"
        return f"{tw}x?"

    def _is_upscale(f):
        """Check if target is larger than source."""
        target = _get_target(f)
        if target is None:
            return False
        _, th = target
        src_h = f.get('height')
        if src_h and th > src_h:
            return True
        return False

    def _rebuild_tree():
        """Rebuild the treeview from the files list."""
        tree.delete(*tree.get_children())
        for i, f in enumerate(files):
            src = f"{f['width']}x{f['height']}" if f['width'] else '?'
            if f.get('hdr'):
                src += f" {f['hdr']}"
            tgt = _target_str(f)
            warn = ' (upscale)' if _is_upscale(f) else ''
            if warn and opt_upscale_method.get() == 'AI (Real-ESRGAN)':
                warn = ' (AI upscale)'
            iid = tree.insert('', 'end', text=f['name'],
                              values=(src, tgt + warn, f['size_str'], f['status']))
        _check_show_method_row()

    def _update_targets():
        """Update target column for all files."""
        items = tree.get_children()
        for i, iid in enumerate(items):
            if i < len(files):
                f = files[i]
                tgt = _target_str(f)
                warn = ' (upscale)' if _is_upscale(f) else ''
                if warn and opt_upscale_method.get() == 'AI (Real-ESRGAN)':
                    warn = ' (AI upscale)'
                tree.set(iid, 'target_res', tgt + warn)
        _check_show_method_row()

    # Bind custom entry changes to update targets
    opt_custom_w.trace_add('write', lambda *a: _update_targets())
    opt_custom_h.trace_add('write', lambda *a: _update_targets())

    # ── Double-click a file → per-file CUSTOM WIDTH override (height auto-fills from aspect) ──
    def _open_width_override_dialog(f):
        src_w, src_h = f.get('width') or 0, f.get('height') or 0
        if not (src_w and src_h):          # not probed yet (e.g. just drag-dropped) — probe now
            try:
                _pw, _ph, *_r = _probe_video_info(f['path'])
                src_w, src_h = _pw or 0, _ph or 0
            except Exception:
                pass
        dlg = tk.Toplevel(win)
        dlg.title(f"Custom Width - {f['name']}")
        dlg.transient(win)
        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill='both', expand=True)
        ttk.Label(frm, text=f"Source: {src_w or '?'}x{src_h or '?'}   (height auto-fills from aspect)").grid(
            row=0, column=0, columnspan=2, sticky='w', pady=(0, 10))
        ttk.Label(frm, text="Target width (px):").grid(row=1, column=0, sticky='w')
        # Pre-fill so the box is NEVER blank: override -> target-res width -> source -> 1920.
        _pref = f.get('target_width_override')
        if not _pref:
            _t = _get_target(f)
            _pref = (_t[0] if (_t and _t[0]) else src_w) or 1920
        wv = tk.StringVar(value=str(_pref or ''))
        ent = ttk.Entry(frm, textvariable=wv, width=10)
        ent.grid(row=1, column=1, sticky='w', padx=(6, 0))
        prev = ttk.Label(frm, text='')
        prev.grid(row=2, column=0, columnspan=2, sticky='w', pady=(6, 0))

        def _upd(*_a):
            t = wv.get().strip()
            if not t:
                prev.configure(text="Blank = use the Target Resolution above")
                return
            try:
                w = int(t)
            except ValueError:
                prev.configure(text="→ enter a number")
                return
            if w % 2:
                w += 1
            if src_w and src_h:
                h = int(round(src_h * w / src_w))
                if h % 2:
                    h += 1
                prev.configure(text=f"→ {w}×{h}")
            else:
                prev.configure(text=f"→ width {w}")
        wv.trace_add('write', _upd)
        _upd()

        def _apply():
            t = wv.get().strip()
            if t.isdigit():
                f['target_width_override'] = int(t)
            else:
                f.pop('target_width_override', None)
            _update_targets()
            dlg.destroy()

        def _clear():
            f.pop('target_width_override', None)
            _update_targets()
            dlg.destroy()

        btns = ttk.Frame(frm)
        btns.grid(row=3, column=0, columnspan=2, sticky='e', pady=(12, 0))
        ttk.Button(btns, text="Clear", command=_clear).pack(side='left', padx=4)
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side='left', padx=4)
        ttk.Button(btns, text="Apply", command=_apply).pack(side='left', padx=4)
        ent.focus()
        ent.bind('<Return>', lambda e: _apply())
        # Make it modal AFTER the window is mapped — grab_set on an unviewable window fails.
        try:
            dlg.wait_visibility()
            dlg.grab_set()
        except Exception:
            pass

    def _on_tree_double_click(event):
        item = tree.identify_row(event.y)
        if not item:
            return
        idx = tree.index(item)
        if 0 <= idx < len(files):
            _open_width_override_dialog(files[idx])
    tree.bind('<Double-1>', _on_tree_double_click)

    def _clear_files():
        files.clear()
        tree.delete(*tree.get_children())

    def _update_status(index, status):
        items = tree.get_children()
        if index < len(items):
            tree.set(items[index], 'status', status)
        if index < len(files):
            files[index]['status'] = status

    def _update_progress(pct, eta_str=''):
        """Update progress bar and label from any thread."""
        if parallel_mode[0]:
            return  # in parallel mode the bar shows OVERALL progress (see _set_overall)
        def _do():
            progress_var.set(min(100.0, pct))
            progress_label.configure(text=eta_str)
        win.after(0, _do)

    def _reset_progress():
        """Reset progress bar and label."""
        def _do():
            progress_var.set(0.0)
            progress_label.configure(text='')
        win.after(0, _do)

    def _parse_ffmpeg_time(time_str):
        """Parse ffmpeg time string (HH:MM:SS.xx) to seconds."""
        try:
            parts = time_str.strip().split(':')
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
            elif len(parts) == 2:
                return int(parts[0]) * 60 + float(parts[1])
            return float(parts[0])
        except (ValueError, IndexError):
            return 0.0

    # ═══════════════════════════════════════════════════════════════
    # Processing
    # ═══════════════════════════════════════════════════════════════

    def _build_cmd(f, gpu=None, cpu_tonemap=False):
        """Build ffmpeg command for scaling a single file.
        gpu = CUDA device index the job is pinned to (the Vulkan tone-map uses the same card).
        cpu_tonemap = force the CPU tone-map chain (the retry when the GPU one fails).
        Returns (cmd_list, output_path) or (None, None).
        """
        input_path = f['path']
        base = Path(input_path).stem
        ext = opt_container.get()

        target = _get_target(f)
        if target is None:
            return None, None  # no scaling needed

        target_w, nominal_h = target
        if target_w % 2 != 0:
            target_w += 1

        # Encoder setup
        enc_label = opt_encoder.get()
        bid = encoder_ids.get(enc_label, 'cpu')
        codec_name = opt_codec.get()
        codec_info = VIDEO_CODEC_MAP.get(codec_name, VIDEO_CODEC_MAP['H.265 / HEVC'])

        if bid == 'cpu':
            video_enc = codec_info['cpu_encoder']
        else:
            backend = GPU_BACKENDS.get(bid, {})
            video_enc = backend.get('encoders', {}).get(codec_name)
            if not video_enc:
                video_enc = codec_info['cpu_encoder']
                bid = 'cpu'

        # Output path
        res_tag = f"{nominal_h}p" if nominal_h else f"{target_w}w"
        if opt_output_mode.get() == 'folder' and opt_output_folder.get():
            out_dir = opt_output_folder.get()
            os.makedirs(out_dir, exist_ok=True)
            out_path = os.path.join(out_dir, f"{base}-{res_tag}{ext}")
        else:
            out_path = str(Path(input_path).parent / f"{base}-{res_tag}{ext}")

        # WIDTH-LOCK: lock the width, height follows the actual content aspect ratio
        # (probed via 1-frame decode which respects H.264 SPS crop metadata).
        src_w = f.get('width') or 1920
        src_h = f.get('height') or 1080
        if src_w > 0:
            target_h = int(round(src_h * target_w / src_w))
            if target_h % 2 != 0:
                target_h += 1
        else:
            target_h = nominal_h or int(round(target_w * 9 / 16))

        # HDR → SDR tone mapping requested and file is actually HDR?
        do_tonemap = opt_hdr_to_sdr.get() and bool(f.get('hdr'))
        # ...on the GPU when we can: decode + tone map + resize all in libplacebo (Vulkan).
        # NVIDIA only (Vulkan index N = CUDA index N on this box, checked 2026-11-14).
        gpu_tonemap = (do_tonemap and bid == 'nvenc' and not cpu_tonemap
                       and _libplacebo_available())

        # Build command
        cmd = ['ffmpeg', '-y']

        if gpu_tonemap:
            _dev = gpu[0] if isinstance(gpu, (list, tuple)) else gpu
            vk = 'vulkan=vk' + (f':{_dev}' if _dev is not None else '')
            cmd.extend(['-init_hw_device', vk, '-hwaccel', 'vulkan', '-hwaccel_device', 'vk',
                        '-hwaccel_output_format', 'vulkan'])

        # HW accel for GPU decode — disabled when tone mapping because
        # the zscale/tonemap filters require CPU (system memory) frames
        if bid != 'cpu' and bid in GPU_BACKENDS and not do_tonemap:
            backend_info = GPU_BACKENDS[bid]
            cmd.extend(backend_info['hwaccel'])

        cmd.extend(['-i', input_path])

        # Map all streams — without explicit -map, ffmpeg only picks
        # one "best" stream per type (stripping extra audio/subtitle tracks)
        cmd.extend(['-map', '0:v:0?',   # first video stream
                    '-map', '0:a?',      # all audio streams
                    '-map', '0:s?'])      # all subtitle streams

        # Scale filter — uses explicit dimensions calculated from actual
        # decoded content size, so it works correctly with CUDA hwaccel
        # (which may deliver padded frames for cropped H.264 content)
        scale_vf = _build_scale_filter(target_w, target_h, bid if bid != 'cpu' and not do_tonemap else None)

        if gpu_tonemap:
            cmd.extend(['-vf', f'{_libplacebo_tonemap_filter(target_w, target_h)},setsar=1:1'])
        elif do_tonemap:
            # HDR → SDR tone mapping filter chain (CPU filters):
            #   zscale  — convert to linear light in BT.2020
            #   tonemap — compress HDR luminance to SDR range
            #   zscale  — convert to BT.709 (standard HD color space)
            #   format  — convert to 8-bit YUV for SDR output
            tonemap_chain = (
                'zscale=t=linear:npl=100,'
                'format=gbrpf32le,'
                'tonemap=hable:desat=0,'
                'zscale=p=bt709:t=bt709:m=bt709:r=tv,'
                'format=yuv420p'
            )
            if scale_vf:
                cmd.extend(['-vf', f'{scale_vf},{tonemap_chain},setsar=1:1'])
            else:
                cmd.extend(['-vf', f'{tonemap_chain},setsar=1:1'])
        elif scale_vf:
            if bid != 'cpu' and bid in GPU_BACKENDS:
                # GPU path: keep frames in GPU memory for the encoder.
                # Use scale_cuda only; SAR is set via encoder option below.
                cmd.extend(['-vf', scale_vf])
            else:
                # CPU path: straightforward filter chain with setsar
                cmd.extend(['-vf', f'{scale_vf},setsar=1:1'])

        # Video encoder
        cmd.extend(['-c:v', video_enc])

        # Force square pixels (SAR 1:1) for GPU path — can't use setsar
        # filter on hardware frames, so set it as an encoder/muxer option.
        # When tone mapping, filters run on CPU so setsar is already applied.
        if bid != 'cpu' and bid in GPU_BACKENDS and not do_tonemap:
            cmd.extend(['-sar', '1:1'])

        # When tone mapping HDR → SDR, explicitly tag the output as BT.709
        # so players don't misinterpret the color space
        if do_tonemap:
            cmd.extend(['-colorspace', 'bt709', '-color_primaries', 'bt709',
                        '-color_trc', 'bt709'])

        # Preset
        preset = opt_preset.get()
        if preset:
            if bid != 'cpu' and bid in GPU_BACKENDS:
                flag = GPU_BACKENDS[bid].get('preset_flag', '-preset')
                if flag:
                    cmd.extend([flag, preset])
            else:
                cmd.extend(['-preset', preset])

        # CRF / quality
        crf = opt_crf.get()
        if crf:
            if bid == 'cpu':
                crf_flag = codec_info.get('crf_flag', '-crf')
                if crf_flag:
                    cmd.extend([crf_flag, crf])
            else:
                backend = GPU_BACKENDS.get(bid, {})
                cq_flag = backend.get('cq_flag')
                if cq_flag:
                    cmd.extend([cq_flag, crf])

        # Audio
        audio = opt_audio.get()
        if audio == 'copy':
            cmd.extend(['-c:a', 'copy'])
        else:
            cmd.extend(['-c:a', audio])
            if audio not in ('flac',):
                cmd.extend(['-b:a', '128k'])

        # Subtitles — pick a codec the OUTPUT container can actually hold, not a blanket copy.
        # (mov_text→MKV copy failed with ffmpeg 218: the muxer rejected the stream and the whole
        # pipeline collapsed, surfacing as a bogus scale-filter error.)
        _sub_c = _scaler_sub_codec(input_path, out_path)
        if _sub_c:
            cmd.extend(['-c:s', _sub_c])

        cmd.append(out_path)
        return cmd, out_path

    def _process_one(i, f, gpu=None, cpu_tonemap=False):
        """Process a single file. Returns True on success. gpu = CUDA device index to pin to.
        cpu_tonemap = skip the GPU tone map (set on the automatic retry after it fails)."""
        if stop_flag[0]:
            return False

        target = _get_target(f)
        if target is None:
            win.after(0, lambda: _update_status(i, 'Skipped'))
            _log(f"  Skipped (Original): {f['name']}", 'WARNING')
            return True

        # AI runs whenever it's explicitly selected and there's a target (target is non-None
        # here — None was skipped above). NOT gated on a size increase: same-res or downscale
        # is a valid AI clean-up pass — the model runs, then output scales to target. (2026-07-28)
        use_ai = (opt_upscale_method.get() == 'AI (Real-ESRGAN)')

        if _is_upscale(f) and not use_ai:
            _log(f"  Warning: upscaling {f['name']} ({f['height']}p -> {target[1]}p)", 'WARNING')

        win.after(0, lambda: _update_status(i, 'Processing...'))

        if use_ai:
            return _process_one_ai(i, f, target, gpu)

        hdr_note = f" (HDR → SDR)" if opt_hdr_to_sdr.get() and f.get('hdr') else ''
        _log(f"  Scaling: {f['name']} -> {_target_str(f)}{hdr_note}", 'INFO')
        _update_progress(0.0, f"File {i + 1}/{len(files)}: {f['name']}")

        try:
            cmd, out_path = _build_cmd(f, gpu, cpu_tonemap)
            gpu_tonemap = 'libplacebo' in ' '.join(cmd or [])
            if gpu_tonemap:
                _log("  HDR → SDR on the GPU (libplacebo)", 'INFO')
            if cmd is None:
                win.after(0, lambda: _update_status(i, 'Skipped'))
                return True

            _log(f"  {' '.join(cmd)}", 'INFO')

            import time as _time
            import re as _re
            file_start_time = _time.monotonic()
            duration = f.get('duration') or 0
            last_update = [0.0]  # throttle UI updates

            _env = None
            if gpu is not None:
                _dev = gpu[0] if isinstance(gpu, (list, tuple)) else gpu
                _env = {**os.environ, 'CUDA_VISIBLE_DEVICES': str(_dev)}
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, env=_env)
            _reg_proc(proc)

            # ffmpeg outputs progress with \r (carriage return), not \n
            # Read character by character and split on \r or \n
            line_buf = []
            while True:
                if stop_flag[0]:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    break
                ch = proc.stdout.read(1)
                if not ch:
                    break
                if ch in ('\r', '\n'):
                    line = ''.join(line_buf).strip()
                    line_buf = []
                    if not line:
                        continue

                    time_match = _re.search(r'time=(\d+:\d+:\d+\.\d+)', line)
                    speed_match = _re.search(r'speed=\s*([\d.]+)x', line)

                    if time_match and duration > 0:
                        now = _time.monotonic()
                        if now - last_update[0] < 0.3:
                            continue  # throttle to ~3 updates/sec
                        last_update[0] = now

                        current_time = _parse_ffmpeg_time(time_match.group(1))
                        pct = min(99.9, (current_time / duration) * 100)
                        remaining = duration - current_time

                        eta_str = ''
                        if speed_match:
                            speed = float(speed_match.group(1))
                            if speed > 0:
                                eta_secs = remaining / speed
                                if eta_secs >= 3600:
                                    eta_str = f"{int(eta_secs // 3600)}h {int((eta_secs % 3600) // 60)}m left"
                                elif eta_secs >= 60:
                                    eta_str = f"{int(eta_secs // 60)}m {int(eta_secs % 60)}s left"
                                else:
                                    eta_str = f"{int(eta_secs)}s left"

                        status_text = f"{pct:.0f}%"
                        if eta_str:
                            status_text += f" ({eta_str})"
                        label_text = f"File {i + 1}/{len(files)}: {pct:.0f}%"
                        if eta_str:
                            label_text += f" \u2014 {eta_str}"

                        _update_progress(pct, label_text)
                        win.after(0, lambda s=status_text: _update_status(i, s))
                else:
                    line_buf.append(ch)

            proc.wait()
            _unreg_proc(proc)
            elapsed = _time.monotonic() - file_start_time

            # If stopped by user, clean up partial file and return
            if stop_flag[0]:
                if os.path.isfile(out_path):
                    try:
                        os.remove(out_path)
                    except OSError:
                        pass
                _log(f"  Stopped: {f['name']}", 'WARNING')
                win.after(0, lambda: _update_status(i, 'Stopped'))
                return False

            if proc.returncode == 0 and os.path.isfile(out_path):
                size = os.path.getsize(out_path)
                if size > 0:
                    if size >= 1_073_741_824:
                        sz = f"{size / 1_073_741_824:.1f} GB"
                    else:
                        sz = f"{size / 1_048_576:.0f} MB"
                    # Format elapsed time
                    if elapsed >= 3600:
                        elapsed_str = f"{int(elapsed // 3600)}h {int((elapsed % 3600) // 60)}m {int(elapsed % 60)}s"
                    elif elapsed >= 60:
                        elapsed_str = f"{int(elapsed // 60)}m {int(elapsed % 60)}s"
                    else:
                        elapsed_str = f"{int(elapsed)}s"
                    _update_progress(100.0, f"File {i + 1}/{len(files)}: Done in {elapsed_str}")
                    win.after(0, lambda: _update_status(i, f'Done ({sz})'))
                    _log(f"  Done: {os.path.basename(out_path)} ({sz}, {elapsed_str})", 'SUCCESS')

                    # In-place: replace original
                    if opt_output_mode.get() == 'inplace':
                        try:
                            os.replace(out_path, f['path'])
                            _log(f"  Replaced original", 'INFO')
                        except OSError as e:
                            _log(f"  Could not replace original: {e}", 'WARNING')
                    return True
                else:
                    os.remove(out_path)
                    win.after(0, lambda: _update_status(i, 'Failed'))
                    _log(f"  Failed: empty output", 'ERROR')
                    return False
            else:
                if os.path.isfile(out_path):
                    try:
                        os.remove(out_path)
                    except OSError:
                        pass
                if gpu_tonemap:
                    # GPU tone map failed (driver, odd codec Vulkan can't decode...) - the CPU
                    # chain is slower but proven, so redo the file that way rather than fail it.
                    _log(f"  GPU HDR → SDR failed (ffmpeg {proc.returncode}); retrying on the CPU", 'WARNING')
                    return _process_one(i, f, gpu, cpu_tonemap=True)
                win.after(0, lambda: _update_status(i, 'Failed'))
                _log(f"  Failed: ffmpeg returned {proc.returncode}", 'ERROR')
                return False

        except Exception as e:
            win.after(0, lambda: _update_status(i, 'Error'))
            _log(f"  Error: {e}", 'ERROR')
            return False

    def _process_one_ai(i, f, target, gpu=None):
        """Process a single file using AI upscaling. Returns True on success. gpu = CUDA device index."""
        import time as _time

        if not _ai_installed():
            _log("  Selected upscale engine isn't ready — use the Install button", 'ERROR')
            win.after(0, lambda: _update_status(i, 'Error'))
            return False

        _, target_h = target
        model_name = opt_ai_model.get()
        eng = 'PyTorch/CUDA' if _ai_is_torch() else 'ncnn-vulkan'
        _log(f"  AI upscaling ({eng}): {f['name']} -> {_target_str(f)} ({model_name})", 'INFO')
        _update_progress(0.0, f"File {i + 1}/{len(files)}: AI upscale — {f['name']}")

        # Build output path
        input_path = f['path']
        base = Path(input_path).stem
        ext = opt_container.get()
        res_tag = f"{target_h}p-ai"
        if opt_output_mode.get() == 'folder' and opt_output_folder.get():
            out_dir = opt_output_folder.get()
            os.makedirs(out_dir, exist_ok=True)
            out_path = os.path.join(out_dir, f"{base}-{res_tag}{ext}")
        else:
            out_path = str(Path(input_path).parent / f"{base}-{res_tag}{ext}")

        # ── Optional source pre-clean (deblock/denoise/deband) BEFORE the AI upscale ──
        # Feeds a cleaned temp to whichever engine so the upscaler works on honest pixels
        # instead of sharpening DivX/Xvid artifacts. None on failure → the original is used.
        cleaned_tmp = None
        ai_input = input_path
        clean_mode = opt_source_clean.get()
        if clean_mode and clean_mode != 'Off' and not stop_flag[0]:
            cleaned_tmp = _apply_source_clean(input_path, clean_mode, _log)
            if cleaned_tmp:
                ai_input = cleaned_tmp

        # Determine encoder
        enc_label = opt_encoder.get()
        bid = encoder_ids.get(enc_label, 'cpu')
        codec_name = opt_codec.get()
        codec_info = VIDEO_CODEC_MAP.get(codec_name, VIDEO_CODEC_MAP['H.265 / HEVC'])
        if bid == 'cpu':
            video_enc = codec_info['cpu_encoder']
        else:
            backend = GPU_BACKENDS.get(bid, {})
            video_enc = backend.get('encoders', {}).get(codec_name)
            if not video_enc:
                video_enc = codec_info['cpu_encoder']
        video_enc = _ai_encoder_for(codec_name, video_enc)  # torch → nvenc for this codec

        file_start_time = _time.monotonic()

        job = _make_ai_job(
            input_path=ai_input,
            output_path=out_path,
            model_name=model_name,
            target_height=target_h,
            video_encoder=video_enc,
            crf=opt_crf.get(),
            preset=opt_preset.get(),
            audio_codec=opt_audio.get(),
            gpu_id=(gpu if gpu is not None else _resolve_ai_gpu()),
            tta=opt_ai_tta.get(),
            strength=opt_ai_strength.get(),
            log_callback=lambda m, l: _log(f"  {m}", l),
            progress_callback=lambda p, s: (
                _update_progress(p, f"File {i + 1}/{len(files)}: {s}"),
                win.after(0, lambda s2=f"{p:.0f}%": _update_status(i, s2))
                if not stop_flag[0] else None
            ),
        )
        _reg_proc(job)  # track for stop (parallel-safe)

        # Check for stop
        def _check_stop():
            if stop_flag[0]:
                job.cancel()
        stop_check_id = win.after(500, _check_stop)

        try:
            success = job.run()
        finally:
            try:
                win.after_cancel(stop_check_id)
            except Exception:
                pass
            _unreg_proc(job)
            if cleaned_tmp and os.path.exists(cleaned_tmp):
                try:
                    os.remove(cleaned_tmp)
                except OSError:
                    pass

        elapsed = _time.monotonic() - file_start_time

        if stop_flag[0]:
            if os.path.isfile(out_path):
                try:
                    os.remove(out_path)
                except OSError:
                    pass
            _log(f"  Stopped: {f['name']}", 'WARNING')
            win.after(0, lambda: _update_status(i, 'Stopped'))
            return False

        if success and os.path.isfile(out_path):
            size = os.path.getsize(out_path)
            if size > 0:
                if size >= 1_073_741_824:
                    sz = f"{size / 1_073_741_824:.1f} GB"
                else:
                    sz = f"{size / 1_048_576:.0f} MB"
                if elapsed >= 3600:
                    elapsed_str = f"{int(elapsed // 3600)}h {int((elapsed % 3600) // 60)}m"
                elif elapsed >= 60:
                    elapsed_str = f"{int(elapsed // 60)}m {int(elapsed % 60)}s"
                else:
                    elapsed_str = f"{int(elapsed)}s"
                _update_progress(100.0, f"File {i + 1}/{len(files)}: Done in {elapsed_str}")
                win.after(0, lambda: _update_status(i, f'Done ({sz})'))
                _log(f"  Done: {os.path.basename(out_path)} ({sz}, {elapsed_str})", 'SUCCESS')

                if opt_output_mode.get() == 'inplace':
                    try:
                        os.replace(out_path, f['path'])
                        _log(f"  Replaced original", 'INFO')
                    except OSError as e:
                        _log(f"  Could not replace original: {e}", 'WARNING')
                return True
            else:
                os.remove(out_path)

        win.after(0, lambda: _update_status(i, 'Failed'))
        _log(f"  AI upscale failed for: {f['name']}", 'ERROR')
        return False

    def _start_processing():
        if processing[0]:
            return
        if not files:
            messagebox.showinfo("Docflix Media Rescale", "Add files first.", parent=win)
            return
        if _get_target(files[0]) is None:
            messagebox.showinfo("Docflix Media Rescale",
                                "Resolution is set to 'Original' — nothing to scale.",
                                parent=win)
            return
        if opt_output_mode.get() == 'folder' and not opt_output_folder.get():
            messagebox.showinfo("Docflix Media Rescale",
                                "Please select an output folder.", parent=win)
            return

        processing[0] = True
        stop_flag[0] = False
        process_btn.configure(state='disabled')
        stop_btn.configure(state='normal')

        def _run():
            total = len(files)
            # One worker per NVIDIA GPU when a GPU encoder is selected; else a single lane.
            try:
                from .gpu import enumerate_nvidia_gpus
                gpu_list = [g['index'] for g in enumerate_nvidia_gpus()]
            except Exception:
                gpu_list = []
            is_gpu = encoder_ids.get(opt_encoder.get(), 'cpu') != 'cpu'
            ai_mode = (opt_upscale_method.get() == 'AI (Real-ESRGAN)')
            if ai_mode and len(gpu_list) > 1:
                # Both AI engines split ONE job across all cards internally (ncnn via
                # -g 0,1; torch via per-GPU frame-range workers), so run one job at a
                # time using every card — no doubled CPU frame-extraction.
                lanes = [gpu_list]                     # single lane; gpu = the full list [0, 1]
            elif is_gpu and len(gpu_list) > 1:
                lanes = gpu_list                       # NVENC scale: one job per card
            else:
                lanes = [gpu_list[0] if (is_gpu and gpu_list) else None]
            n = len(lanes)
            parallel_mode[0] = (n > 1)
            if ai_mode and len(gpu_list) > 1:
                _log(f"Processing {total} file(s) — AI upscale: 1 job across {len(gpu_list)} GPUs...", 'INFO')
            else:
                _log(f"Processing {total} file(s) across {n} GPU{'s' if n > 1 else ''}...", 'INFO')
            if parallel_mode[0]:
                _set_overall(0, total)

            counters = {'done': 0, 'failed': 0, 'next': 0, 'busy': 0}
            # ⚠️ A Condition, not a bare Lock. An idle lane has to be able to WAIT for
            # work that has not been added yet — see the comment on _worker below.
            clock = threading.Condition()

            def _worker(gpu):
                while True:
                    with clock:
                        while True:
                            if stop_flag[0]:
                                clock.notify_all()
                                return
                            # ⚠️ len(files) LIVE, never the `total` snapshot taken
                            # before the run started. Tony, 2026-09-17: "If a user adds
                            # a file and starts the process and then adds more while
                            # that first one is running, when the first one finishes,
                            # it doesn't continue to the ones just added." Add Files is
                            # not disabled during a run, so the files really did land in
                            # the list — the worker just stopped at the old count.
                            #
                            # ⚠️ Read the ITEM inside the lock too. `Clear` is live
                            # during a run, and files[idx] outside the lock on a
                            # just-emptied list is an IndexError on a worker thread —
                            # a silently dead lane, not a traceback anyone sees.
                            if counters['next'] < len(files):
                                idx = counters['next']
                                f_item = files[idx]
                                counters['next'] += 1
                                counters['busy'] += 1
                                break
                            # ⚠️⚠️ NOTHING TO DO RIGHT NOW IS NOT THE SAME AS FINISHED.
                            # Tony, 2026-09-17, after the first fix: "If I add 1 title,
                            # start the process and then add several more, it stays at
                            # using one GPU only." Lanes are spawned ONCE, up front. With
                            # one file queued and two GPU lanes, lane 0 took it and lane 1
                            # found the queue empty and RETURNED — dead inside a
                            # millisecond, and nothing can revive an exited thread. The
                            # first fix kept the surviving lane going but could not bring
                            # the other one back, so the whole run stayed on one card.
                            #
                            # An idle lane now waits while ANY lane is still busy, because
                            # the user can still be adding files. The run ends only when
                            # the queue is empty AND every lane is idle — at which point
                            # there is genuinely no more work and no one left to make any.
                            if counters['busy'] == 0:
                                clock.notify_all()      # release the other idle lanes
                                return
                            clock.wait(0.25)            # timeout: also re-checks stop_flag
                    # ⚠️ try/finally is LOAD-BEARING, and it is new risk this fix
                    # introduced. The idle-wait above blocks while `busy` > 0, so if
                    # _process_one ever raises, `busy` would never come back down and
                    # every other lane would wait forever — the app would look frozen
                    # with no error anywhere. The old exit-on-empty worker had no such
                    # failure mode: an exception just killed that one thread.
                    # A hang is worse than the bug being fixed.
                    ok = False
                    try:
                        ok = _process_one(idx, f_item, gpu)
                    except Exception as e:                       # noqa: BLE001
                        _log(f"  Rescale worker error on {f_item.get('name', '?')}: "
                             f"{e}", 'ERROR')
                    finally:
                        with clock:
                            counters['busy'] -= 1
                            if ok:
                                counters['done'] += 1
                            else:
                                counters['failed'] += 1
                            completed = counters['done'] + counters['failed']
                            live_total = len(files)
                            clock.notify_all()
                    if parallel_mode[0]:
                        _set_overall(completed, live_total)

            # ⚠️ Respawn loop. The wait above closes the gap while a lane is working, but
            # there is still a hair-thin window where every lane has gone idle and exited
            # and the user adds a file in that instant. Re-checking after the join costs
            # nothing and makes "added a file, nothing happened" impossible rather than
            # merely unlikely.
            while True:
                threads = [threading.Thread(target=_worker, args=(g,), daemon=True)
                           for g in lanes]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                with clock:
                    if stop_flag[0] or counters['next'] >= len(files):
                        break

            done, failed = counters['done'], counters['failed']
            parallel_mode[0] = False
            # ⚠️ Live count again, for the same reason. With `total` the summary read
            # "Done: 1/1 files" after processing four, and the skipped figure could go
            # NEGATIVE — a report that contradicts the work that was actually done.
            final_total = len(files)
            _log(f"Complete: {done} done, {failed} failed, "
                 f"{max(0, final_total - done - failed)} skipped", 'INFO')
            _update_progress(100.0 if done > 0 else 0.0,
                            f"Done: {done}/{final_total} files")
            processing[0] = False
            win.after(0, lambda: process_btn.configure(state='normal'))
            win.after(0, lambda: stop_btn.configure(state='disabled'))

        t = threading.Thread(target=_run, daemon=True)
        t.start()

    def _stop():
        stop_flag[0] = True
        # Kill ALL in-flight jobs immediately (one per GPU in parallel mode)
        with procs_lock:
            procs = list(active_procs)
        for proc in procs:
            try:
                if isinstance(proc, (ai_upscaler.AIUpscaleJob,
                                     torch_upscaler.TorchUpscaleJob)):
                    proc.cancel()
                else:
                    proc.kill()
            except Exception:
                pass

    def _collect_paths(paths):
        """Video files from a mix of files and folders (folders scanned recursively)."""
        collected = []
        for p in paths:
            p = p.strip()
            if not p or os.path.basename(p).startswith('.'):
                continue
            if os.path.isfile(p) and Path(p).suffix.lower() in VIDEO_EXTENSIONS:
                collected.append(p)
            elif os.path.isdir(p):
                for root_dir, dirs, fnames in os.walk(p):
                    dirs[:] = [d for d in dirs if not d.startswith('.')]
                    for fn in sorted(fnames):
                        if fn.startswith('.'):
                            continue
                        if Path(fn).suffix.lower() in VIDEO_EXTENSIONS:
                            collected.append(os.path.join(root_dir, fn))
        return collected

    # ── Drag and drop ──
    if HAS_DND:
        try:
            def _parse_drop_paths(raw):
                """Parse file paths from drag-and-drop event data."""
                paths = []
                if 'file://' in raw:
                    from urllib.parse import unquote, urlparse
                    # file:// URIs may be separated by \r\n or \n, not just spaces
                    import re as _dnd_re
                    uris = _dnd_re.findall(r'file://\S+', raw)
                    for uri in uris:
                        parsed = urlparse(uri)
                        paths.append(unquote(parsed.path))
                else:
                    # ⚠️ DO NOT parse a Tcl list with a regex. Braces NEST in
                    # Tcl, so `\{([^}]+)\}` stops at the first inner '}' and a
                    # filename containing braces is torn in half:
                    #   {/x/Haven - S02E11 {Commentary}.mkv}
                    #     -> '/x/Haven - S02E11 {Commentary'  and  '.mkv}'
                    # Neither exists, so the drop silently added nothing. That
                    # broke every {Commentary} and {edition-...} file while
                    # looking perfectly fine on everything else.
                    # tk.splitlist() is Tcl's own parser and handles nesting,
                    # braced and unbraced tokens alike.
                    try:
                        paths = list(win.tk.splitlist(raw))
                    except Exception:
                        paths = raw.split()
                return paths

            def _on_drop(event):
                raw = event.data
                paths = _parse_drop_paths(raw)
                collected = _collect_paths(paths)
                if collected:
                    _add_files_threaded(collected, source_label="via drag-and-drop")

            # Register DnD on both the tree widget and the window for broad coverage
            tree.drop_target_register(DND_FILES)
            tree.dnd_bind('<<Drop>>', _on_drop)
            win.drop_target_register(DND_FILES)
            win.dnd_bind('<<Drop>>', _on_drop)
        except Exception:
            pass

    # Force Tk to calculate geometry and render all widgets — prevents
    # invisible/blank controls on high-DPI displays until mouse-over
    win.update_idletasks()

    _log("Docflix Media Rescale ready -- add files and select a target resolution", 'INFO')
    _log("Tip: drag and drop video files onto this window", 'INFO')

    # Files/folders handed over at launch (Nemo's right-click "Rescale…")
    if initial_paths:
        collected = _collect_paths(initial_paths)
        if collected:
            _add_files_threaded(collected, source_label="from the file manager")
        else:
            _log("No video files in: " + ", ".join(
                os.path.basename(p.rstrip('/')) or p for p in initial_paths), 'WARNING')


# ═══════════════════════════════════════════════════════════════════
# Standalone launcher
# ═══════════════════════════════════════════════════════════════════

def main():
    """Standalone entry point for the Docflix Media Rescale."""
    from .standalone import create_standalone_root

    root, app = create_standalone_root(
        title="Docflix Media Rescale",
        geometry="920x750",
        minsize=(750, 550),
    )
    app._standalone_mode = True
    open_video_scaler(app, initial_paths=[a for a in sys.argv[1:] if os.path.exists(a)])
    root.mainloop()


if __name__ == '__main__':
    main()
