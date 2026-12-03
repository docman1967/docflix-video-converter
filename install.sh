#!/usr/bin/env bash
#===============================================================================
# Docflix Media Suite — Installer
#
# Usage:
#   ./install.sh              Install or update
#   ./install.sh --uninstall  Remove all installed files
#
# Installs to user-local directories (no sudo required):
#   ~/.local/share/docflix/        App files
#   ~/.local/share/icons/          App icon
#   ~/.local/share/applications/   .desktop launcher
#   ~/.local/bin/docflix           Terminal command
#===============================================================================

set -euo pipefail

#───────────────────────────────────────────────────────────────────────────────
# Config
#───────────────────────────────────────────────────────────────────────────────
APP_NAME="Docflix Media Suite"
APP_CMD="docflix"
INSTALL_DIR="$HOME/.local/share/docflix"
ICON_DIR="$HOME/.local/share/icons"
DESKTOP_DIR="$HOME/.local/share/applications"
BIN_DIR="$HOME/.local/bin"
DESKTOP_FILE="$DESKTOP_DIR/docflix.desktop"
ICON_FILE="$ICON_DIR/docflix.png"
BIN_FILE="$BIN_DIR/$APP_CMD"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_VERSION=$(grep -oP 'APP_VERSION\s*=\s*"\K[^"]+' "$SCRIPT_DIR/modules/constants.py" 2>/dev/null || echo "unknown")

# Files to install (relative to SCRIPT_DIR)
APP_FILES=(
    "video_converter.py"
    "run_converter.sh"
    "logo.png"
)

# Standalone tool commands (name -> module entry point)
TOOL_CMDS=(
    "docflix-subs:subtitle_editor"
    "docflix-rename:tv_renamer"
    "docflix-media:media_processor"
    "docflix-scale:video_scaler"
    "docflix-whisper:whisper_transcriber"
    "docflix-info:media_info"
    "docflix-trailer:trailer_downloader"
    "docflix-extract:sub_ripper"
    "docflix-remux:remux"
)

#───────────────────────────────────────────────────────────────────────────────
# Helpers
#───────────────────────────────────────────────────────────────────────────────
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

info()    { echo -e "${BLUE}  →${NC} $*"; }
success() { echo -e "${GREEN}  ✓${NC} $*"; }
warn()    { echo -e "${YELLOW}  ⚠${NC} $*"; }
error()   { echo -e "${RED}  ✗${NC} $*"; }
header()  { echo -e "\n${BLUE}$*${NC}"; }

#───────────────────────────────────────────────────────────────────────────────
# Uninstall
#───────────────────────────────────────────────────────────────────────────────
uninstall() {
    echo ""
    echo "========================================="
    echo "  🗑️  Uninstalling $APP_NAME"
    echo "========================================="
    echo ""

    local found=0

    if [[ -d "$INSTALL_DIR" ]]; then
        rm -rf "$INSTALL_DIR"
        success "Removed app directory: $INSTALL_DIR"
        found=1
    fi

    if [[ -f "$DESKTOP_FILE" ]]; then
        rm -f "$DESKTOP_FILE"
        success "Removed desktop entry: $DESKTOP_FILE"
        found=1
    fi

    # Remove subtitle editor desktop entry
    local subs_desktop="$DESKTOP_DIR/docflix-subs.desktop"
    if [[ -f "$subs_desktop" ]]; then
        rm -f "$subs_desktop"
        success "Removed desktop entry: $subs_desktop"
    fi

    # Remove media details desktop entry
    local info_desktop="$DESKTOP_DIR/docflix-info.desktop"
    if [[ -f "$info_desktop" ]]; then
        rm -f "$info_desktop"
        success "Removed desktop entry: $info_desktop"
    fi

    # Remove media renamer desktop entry
    local rename_desktop="$DESKTOP_DIR/docflix-rename.desktop"
    if [[ -f "$rename_desktop" ]]; then
        rm -f "$rename_desktop"
        success "Removed desktop entry: $rename_desktop"
    fi

    # Remove the Nemo right-click actions + "Open with" entries for the Sub Extractor
    # and the Media Processor
    local extract_item
    for extract_item in "$HOME/.local/share/nemo/actions/"docflix-*.nemo_action \
                        "$DESKTOP_DIR/docflix-extract.desktop" \
                        "$DESKTOP_DIR/docflix-media.desktop"; do
        if [[ -f "$extract_item" ]]; then
            rm -f "$extract_item"
            success "Removed: $extract_item"
        fi
    done

    if [[ -f "$ICON_FILE" ]]; then
        rm -f "$ICON_FILE"
        success "Removed icon: $ICON_FILE"
        found=1
    fi

    if [[ -f "$BIN_FILE" ]]; then
        rm -f "$BIN_FILE"
        success "Removed command: $BIN_FILE"
        found=1
    fi

    # Remove standalone tool commands
    for entry in "${TOOL_CMDS[@]}"; do
        local cmd_name="${entry%%:*}"
        local cmd_path="$BIN_DIR/$cmd_name"
        if [[ -f "$cmd_path" ]]; then
            rm -f "$cmd_path"
            success "Removed command: $cmd_path"
            found=1
        fi
    done

    # Refresh desktop database
    if command -v update-desktop-database &>/dev/null; then
        update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
    fi

    echo ""
    if [[ $found -eq 1 ]]; then
        echo -e "${GREEN}  ✅ $APP_NAME has been uninstalled.${NC}"
    else
        warn "Nothing to uninstall — $APP_NAME does not appear to be installed."
    fi
    echo ""
    exit 0
}

#───────────────────────────────────────────────────────────────────────────────
# Main install
#───────────────────────────────────────────────────────────────────────────────

# Handle --uninstall flag
if [[ "${1:-}" == "--uninstall" ]]; then
    uninstall
fi

echo ""
echo "========================================="
echo "  🎬 $APP_NAME — Installer"
echo "========================================="
echo ""

#── 1. Check source files ──────────────────────────────────────────────────────
header "Checking source files..."
missing=0
for f in "${APP_FILES[@]}"; do
    if [[ ! -f "$SCRIPT_DIR/$f" ]]; then
        error "Missing source file: $f"
        missing=1
    fi
done
if [[ ! -d "$SCRIPT_DIR/modules" ]] || [[ ! -f "$SCRIPT_DIR/modules/__init__.py" ]]; then
    error "Missing modules/ package directory"
    missing=1
fi
if [[ $missing -eq 1 ]]; then
    echo ""
    error "One or more required files are missing. Please run install.sh from the project directory."
    exit 1
fi
success "All source files found"

#── 2. Check system dependencies ──────────────────────────────────────────────
header "Checking system dependencies..."

MISSING_PKGS=()

if ! command -v python3 &>/dev/null; then
    error "python3 not found"
    MISSING_PKGS+=("python3")
else
    PY_VER=$(python3 --version 2>&1)
    success "python3 found ($PY_VER)"
fi

if ! python3 -c "import tkinter" &>/dev/null; then
    error "python3-tk not found"
    MISSING_PKGS+=("python3-tk")
else
    success "tkinter found"
fi

if ! command -v ffmpeg &>/dev/null; then
    warn "ffmpeg not found — video conversion will not work"
    MISSING_PKGS+=("ffmpeg")
else
    FFMPEG_VER=$(ffmpeg -version 2>&1 | head -1 | awk '{print $3}')
    success "ffmpeg found ($FFMPEG_VER)"
fi

if ! command -v pip3 &>/dev/null; then
    error "pip3 not found"
    MISSING_PKGS+=("python3-pip")
else
    success "pip3 found"
fi

# Optional: Tesseract OCR (for bitmap subtitle conversion)
if command -v tesseract &>/dev/null; then
    TESS_VER=$(tesseract --version 2>&1 | head -1)
    success "tesseract found ($TESS_VER)"
    # Check for English language data
    if tesseract --list-langs 2>&1 | grep -q "^eng$"; then
        success "tesseract English language pack found"
    else
        warn "tesseract English language pack not found"
        MISSING_PKGS+=("tesseract-ocr-eng")
    fi
else
    warn "tesseract-ocr not found (optional — needed for bitmap subtitle OCR)"
    info "Install with: sudo apt install tesseract-ocr tesseract-ocr-eng"
fi

if [[ ${#MISSING_PKGS[@]} -gt 0 ]]; then
    echo ""
    warn "Missing system packages: ${MISSING_PKGS[*]}"
    echo ""
    echo "  Install them with:"
    echo "    sudo apt install ${MISSING_PKGS[*]}"
    echo ""
    read -rp "  Continue anyway? [y/N] " answer
    if [[ ! "$answer" =~ ^[Yy]$ ]]; then
        echo "  Aborted."
        exit 1
    fi
fi

#── 3. Install Python packages ─────────────────────────────────────────────────
header "Installing Python packages..."

install_pip_pkg() {
    local pkg="$1"
    local import_name="${2:-$1}"
    if python3 -c "import $import_name" &>/dev/null; then
        success "$pkg already installed"
    else
        info "Installing $pkg..."
        # Try normal --user install first; if blocked by PEP 668
        # (externally-managed-environment), retry with --break-system-packages
        if pip3 install --user "$pkg" --quiet 2>/dev/null; then
            success "$pkg installed"
        elif pip3 install --user --break-system-packages "$pkg" --quiet 2>/dev/null; then
            success "$pkg installed"
        else
            warn "Failed to install $pkg — some features may not work"
            warn "  You can install manually: pip3 install --user --break-system-packages $pkg"
        fi
    fi
}

install_pip_pkg "tkinterdnd2"
install_pip_pkg "Pillow" "PIL"
install_pip_pkg "pytesseract"
install_pip_pkg "pyspellchecker" "spellchecker"

#── 4. Create install directories ─────────────────────────────────────────────
header "Creating directories..."

mkdir -p "$INSTALL_DIR"
mkdir -p "$INSTALL_DIR/logs"
mkdir -p "$ICON_DIR"
mkdir -p "$DESKTOP_DIR"
mkdir -p "$BIN_DIR"
success "Directories ready"

#── 5. Copy app files ──────────────────────────────────────────────────────────
header "Installing app files..."

for f in "${APP_FILES[@]}"; do
    cp "$SCRIPT_DIR/$f" "$INSTALL_DIR/$f"
    success "Copied $f"
done

# Copy the modules package directory
if [[ -d "$SCRIPT_DIR/modules" ]]; then
    # Remove old package copy first (clean update)
    rm -rf "$INSTALL_DIR/modules"
    cp -r "$SCRIPT_DIR/modules" "$INSTALL_DIR/modules"
    # Remove __pycache__ from installed copy
    find "$INSTALL_DIR/modules" -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
    PKG_COUNT=$(find "$INSTALL_DIR/modules" -name '*.py' | wc -l)
    success "Copied modules/ package ($PKG_COUNT modules)"
fi

# ── Copy docs/ directory (user manual) ──
if [[ -d "$SCRIPT_DIR/docs" ]]; then
    rm -rf "$INSTALL_DIR/docs"
    cp -r "$SCRIPT_DIR/docs" "$INSTALL_DIR/docs"
    success "Copied docs/ directory"
fi

# Ensure scripts are executable
chmod +x "$INSTALL_DIR/run_converter.sh"
chmod +x "$INSTALL_DIR/video_converter.py"

# Generate logo_transparent.png from logo.png (removes white background)
if python3 -c "from PIL import Image" &>/dev/null; then
    info "Generating logo_transparent.png..."
    python3 -W ignore -c "
from PIL import Image
from pathlib import Path
install_dir = Path('$INSTALL_DIR')
src = install_dir / 'logo.png'
dst = install_dir / 'logo_transparent.png'
img = Image.open(src).convert('RGBA')
pixels = list(img.getdata())
new_pixels = [(r, g, b, 0) if r > 200 and g > 200 and b > 200 else (r, g, b, a) for r, g, b, a in pixels]
out = Image.new('RGBA', img.size)
out.putdata(new_pixels)
out.save(dst, 'PNG')
"
    if [[ -f "$INSTALL_DIR/logo_transparent.png" ]]; then
        success "logo_transparent.png generated"
    else
        warn "logo_transparent.png generation failed — app will use emoji fallback"
    fi
else
    warn "Pillow not available yet — logo_transparent.png will be generated on first run"
fi

#── 6. Install icon ────────────────────────────────────────────────────────────
header "Installing icon..."

cp "$SCRIPT_DIR/logo.png" "$ICON_FILE"
success "Icon installed: $ICON_FILE"

#── 7. Create .desktop file ────────────────────────────────────────────────────
header "Creating desktop launcher..."

cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Name=Docflix Media Suite
Comment=Batch video converter, subtitle editor, and media tools
Exec=bash $INSTALL_DIR/run_converter.sh %F
Path=$INSTALL_DIR
Terminal=false
Type=Application
Icon=$ICON_FILE
Categories=AudioVideo;Video;
Keywords=video;convert;hevc;h265;mkv;ffmpeg;
MimeType=video/x-matroska;video/mp4;video/x-msvideo;video/quicktime;video/x-ms-wmv;video/x-flv;video/webm;
StartupNotify=false
StartupWMClass=docflix
EOF

chmod +x "$DESKTOP_FILE"
success "Desktop entry created: $DESKTOP_FILE"

# Subtitle Editor .desktop file (for "Open with" on subtitle files)
SUBS_DESKTOP="$DESKTOP_DIR/docflix-subs.desktop"
cat > "$SUBS_DESKTOP" <<EOF
[Desktop Entry]
Name=Docflix Subtitle Editor
Comment=Edit subtitle files (SRT, ASS, SSA, VTT)
Exec=$BIN_DIR/docflix-subs %F
Terminal=false
Type=Application
Icon=$ICON_FILE
Categories=AudioVideo;Video;
Keywords=subtitle;srt;ass;edit;
MimeType=application/x-subrip;text/x-ssa;text/x-ass;text/vtt;text/plain;
StartupNotify=false
StartupWMClass=docflix
NoDisplay=true
EOF

chmod +x "$SUBS_DESKTOP"
success "Desktop entry created: $SUBS_DESKTOP"

# Media Details .desktop file (for "Open with" on video files)
INFO_DESKTOP="$DESKTOP_DIR/docflix-info.desktop"
cat > "$INFO_DESKTOP" <<EOF
[Desktop Entry]
Name=Docflix Media Details
Comment=View and edit media file details (tracks, metadata, chapters)
Exec=$BIN_DIR/docflix-info %F
Terminal=false
Type=Application
Icon=$ICON_FILE
Categories=AudioVideo;Video;
Keywords=media;info;details;metadata;tracks;ffprobe;
MimeType=video/x-matroska;video/mp4;video/x-msvideo;video/quicktime;video/x-ms-wmv;video/x-flv;video/webm;video/mp2t;video/mpeg;
StartupNotify=false
StartupWMClass=docflix
NoDisplay=true
EOF

chmod +x "$INFO_DESKTOP"
success "Desktop entry created: $INFO_DESKTOP"

# Media Renamer .desktop file (for "Open with" on video files and folders)
RENAME_DESKTOP="$DESKTOP_DIR/docflix-rename.desktop"
cat > "$RENAME_DESKTOP" <<EOF
[Desktop Entry]
Name=Docflix Media Renamer
Comment=Rename TV shows and movies using TVDB/TMDB metadata
Exec=$BIN_DIR/docflix-rename %F
Terminal=false
Type=Application
Icon=$ICON_FILE
Categories=AudioVideo;Video;
Keywords=rename;tv;movie;tvdb;tmdb;media;
MimeType=video/x-matroska;video/mp4;video/x-msvideo;video/quicktime;video/x-ms-wmv;video/x-flv;video/webm;video/mp2t;video/mpeg;inode/directory;
StartupNotify=false
StartupWMClass=docflix
NoDisplay=true
EOF

chmod +x "$RENAME_DESKTOP"
success "Desktop entry created: $RENAME_DESKTOP"

# Nemo right-click action: "Extract Subtitles…" on a folder opens the
# Sub Extractor with every video under it already loaded (scanned recursively).
# A Nemo action, not an "Open with" entry, so it sits directly on the menu.
# Folders only: Nemo's "dir" must be the sole Extensions entry, and Icon-Name must
# be a theme icon name (a file path is ignored).
if command -v nemo &>/dev/null; then
    NEMO_ACTIONS="$HOME/.local/share/nemo/actions"
    mkdir -p "$NEMO_ACTIONS"
    cat > "$NEMO_ACTIONS/docflix-extract.nemo_action" <<EOF
[Nemo Action]
Name=Extract Subtitles…
Comment=Open the Docflix Sub Extractor with %N
Exec=$BIN_DIR/docflix-extract %F
Icon-Name=media-optical
Selection=notnone
Extensions=dir;
Quote=double
EOF
    success "Nemo action created: Extract Subtitles… (right-click a folder)"
    # Same entry for video files (Tony, 12-02: he right-clicked a video and it wasn't
    # there). A second action, because one action can't cover "dir" and extensions.
    cat > "$NEMO_ACTIONS/docflix-extract-files.nemo_action" <<EOF
[Nemo Action]
Name=Extract Subtitles…
Comment=Open the Docflix Sub Extractor with %N
Exec=$BIN_DIR/docflix-extract %F
Icon-Name=media-optical
Selection=notnone
Extensions=mkv;mp4;avi;mov;wmv;flv;webm;ts;m2ts;mts;
Quote=double
EOF
    success "Nemo action created: Extract Subtitles… (right-click video files)"

    # The other tools get their own top-level entries too (Tony, 12-03: separate
    # entries, no submenu). Same two-file rule as above: a "dir" action and a
    # by-extension action, because one action can't cover both.
    #   nemo_tool_action <id> <menu name> <command> <icon> <extensions|-> <with folders: yes|no>
    nemo_tool_action() {
        local id="$1" name="$2" cmd="$3" icon="$4" exts="$5" dirs="$6"
        if [[ "$exts" != "-" ]]; then
            cat > "$NEMO_ACTIONS/docflix-$id-files.nemo_action" <<EOF
[Nemo Action]
Name=$name
Comment=Docflix: open %N here
Exec=$BIN_DIR/$cmd %F
Icon-Name=$icon
Selection=notnone
Extensions=$exts
Quote=double
EOF
        fi
        if [[ "$dirs" == "yes" ]]; then
            cat > "$NEMO_ACTIONS/docflix-$id.nemo_action" <<EOF
[Nemo Action]
Name=$name
Comment=Docflix: open %N here
Exec=$BIN_DIR/$cmd %F
Icon-Name=$icon
Selection=notnone
Extensions=dir;
Quote=double
EOF
        fi
        success "Nemo action created: $name"
    }
    VIDEO_EXTS="mkv;mp4;avi;mov;wmv;flv;webm;ts;m2ts;mts;"
    # Whisper also takes audio and a few more video types (whisper_subtitles.py's lists)
    WHISPER_EXTS="${VIDEO_EXTS}m4v;mpg;mpeg;mp3;wav;flac;aac;ogg;m4a;opus;wma;"
    # Names must not clash with Nemo's own items: plain "Rename…" already exists.
    # Remux takes files only (no folders): the video, plus any .mka/subtitle
    # selected with it to add, so a mixed selection still shows the entry.
    REMUX_EXTS="${VIDEO_EXTS}mka;srt;ass;ssa;vtt;sup;"
    nemo_tool_action media   "Process…"              docflix-media   media-record            "$VIDEO_EXTS"     yes
    nemo_tool_action remux   "Remux…"                docflix-remux   edit-cut                "$REMUX_EXTS"     no
    nemo_tool_action scale   "Rescale…"              docflix-scale   view-fullscreen         "$VIDEO_EXTS"     yes
    nemo_tool_action whisper "Transcribe (Whisper)…" docflix-whisper audio-input-microphone  "$WHISPER_EXTS"   yes
    nemo_tool_action info    "Media Details…"        docflix-info    dialog-information      "$VIDEO_EXTS"     no
    nemo_tool_action rename  "Rename (TVDB/TMDB)…"   docflix-rename  edit-find-replace       "$VIDEO_EXTS"     yes
    # On a video it opens the video's own subtitle tracks (pick one; CC and bitmap/OCR too).
    nemo_tool_action subs    "Edit Subtitles…"       docflix-subs    accessories-text-editor "srt;ass;ssa;vtt;$VIDEO_EXTS" no
fi

# Sub Extractor .desktop file (for "Open with" on video files)
EXTRACT_DESKTOP="$DESKTOP_DIR/docflix-extract.desktop"
cat > "$EXTRACT_DESKTOP" <<EOF
[Desktop Entry]
Name=Docflix Sub Extractor
Comment=Extract embedded, closed-caption and bitmap (OCR) subtitles
Exec=$BIN_DIR/docflix-extract %F
Terminal=false
Type=Application
Icon=$ICON_FILE
Categories=AudioVideo;Video;
Keywords=subtitle;extract;srt;ocr;cc;
MimeType=video/x-matroska;video/mp4;video/x-msvideo;video/quicktime;video/x-ms-wmv;video/x-flv;video/webm;video/mp2t;inode/directory;
StartupNotify=false
StartupWMClass=docflix
NoDisplay=true
EOF
chmod +x "$EXTRACT_DESKTOP"
success "Desktop entry created: $EXTRACT_DESKTOP"

# Media Processor .desktop file (for "Open with" on video files and folders:
# mux encoded videos with their subtitles — Tony, 12-02)
MEDIA_DESKTOP="$DESKTOP_DIR/docflix-media.desktop"
cat > "$MEDIA_DESKTOP" <<EOF
[Desktop Entry]
Name=Docflix Media Processor
Comment=Mux subtitles into videos, convert audio, strip chapters and tags
Exec=$BIN_DIR/docflix-media %F
Terminal=false
Type=Application
Icon=$ICON_FILE
Categories=AudioVideo;Video;
Keywords=mux;subtitle;audio;process;media;
MimeType=video/x-matroska;video/mp4;video/x-msvideo;video/quicktime;video/x-ms-wmv;video/x-flv;video/webm;video/mp2t;inode/directory;
StartupNotify=false
StartupWMClass=docflix
NoDisplay=true
EOF
chmod +x "$MEDIA_DESKTOP"
success "Desktop entry created: $MEDIA_DESKTOP"

# Refresh the desktop database so the app appears in the launcher
if command -v update-desktop-database &>/dev/null; then
    update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
    success "Desktop database updated"
fi

#── 8. Create terminal commands ────────────────────────────────────────────────
header "Creating terminal commands..."

# Main app command
cat > "$BIN_FILE" <<EOF
#!/usr/bin/env bash
exec bash "$INSTALL_DIR/run_converter.sh" "\$@"
EOF

chmod +x "$BIN_FILE"
success "Terminal command created: $BIN_FILE"

# Standalone tool commands
for entry in "${TOOL_CMDS[@]}"; do
    cmd_name="${entry%%:*}"
    module_name="${entry##*:}"
    cmd_path="$BIN_DIR/$cmd_name"
    cat > "$cmd_path" <<EOF
#!/usr/bin/env bash
cd "$INSTALL_DIR"
exec python3 -c "from modules.$module_name import main; main()" "\$@"
EOF
    chmod +x "$cmd_path"
    success "Tool command created: $cmd_path"
done

#── Done ───────────────────────────────────────────────────────────────────────
echo ""
echo "========================================="
echo -e "  ${GREEN}✅ v${APP_VERSION} Installation complete!${NC}"
echo "========================================="
echo ""
echo "  Launch options:"
echo "    • Search your app menu for \"Docflix Media Suite\""
echo "    • Or run from a terminal:  docflix"
echo ""
echo "  Standalone tools:"
echo "    • docflix-subs     Docflix Subtitle Editor"
echo "    • docflix-rename   Docflix Media Renamer"
echo "    • docflix-media    Docflix Media Processor"
echo "    • docflix-scale    Docflix Media Rescale"
echo "    • docflix-whisper  Docflix Whisper Transcriber"
echo "    • docflix-info    Docflix Media Details"
echo "    • docflix-extract  Docflix Sub Extractor  (Nemo: right-click a folder → Extract Subtitles…)"
echo "    • docflix-remux    Docflix Remux  (Nemo: right-click a video → Remux…)"
echo ""
echo "  To uninstall:"
echo "    $SCRIPT_DIR/install.sh --uninstall"
echo ""
