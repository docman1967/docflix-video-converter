"""
Docflix Media Suite — Subtitle Editor

Full-featured subtitle editor with inline text editing,
filters, timing tools, search/replace, spell check,
Smart Sync, and OCR support.

The editor is `open_standalone_subtitle_editor(app, ...)`: an independent
window opened from the Tools menu, a standalone launch, or — via
`auto_video`/`auto_stream`/`auto_external` — directly on a queue file's
subtitle stream or an external .srt. Formerly there were two editors that
had drifted apart; the stream editor was folded into this one (2026-07-23).
"""

import json
import os
import re
import shutil
from pathlib import Path
import subprocess
import sys
import threading
import tkinter as tk
from types import SimpleNamespace
from tkinter import ttk, filedialog, messagebox

from .constants import (
    VIDEO_EXTENSIONS, SUBTITLE_EXTENSIONS, BITMAP_SUB_CODECS,
    MAX_CHARS_PER_LINE,
)
from .utils import (
    create_tooltip, get_subtitle_streams, get_video_duration,
    # ⚠️ get_all_streams was MISSING here until 2026-08-08, and do_save_file
    # calls it — so "save an edited subtitle back into the video" raised
    # NameError every single time, on the one path that re-muxes. Nothing else
    # uses it, so external .srt editing was unaffected and it went unnoticed.
    # A NameError on a rarely-taken branch is invisible until someone takes it.
    get_all_streams,
    scaled_geometry, scaled_minsize, ask_open_file, ask_save_file,
    center_window_on_parent,
    # ⚠️ These read/write BOTH prefs stores. Do not reach for app._prefs
    # instead — the main app never sets it, so a tool that trusts it starts
    # from defaults every launch, and writing one store only is what made the
    # Fix-ALL-CAPS setting silently do nothing (3.19.3).
    load_module_prefs, save_module_prefs,
)
from .ocr_suspect import check_width_ratio
from .subtitle_filters import (
    parse_srt, write_srt, srt_ts_to_ms, ms_to_srt_ts,
    cue_char_len, cue_start_ms, cue_duration_ms, cue_cps,
    filter_remove_hi, filter_remove_caps_hi,
    filter_remove_music_notes, filter_fix_caps,
    filter_remove_tags, filter_remove_ads,
    filter_fix_ocr,
    filter_remove_offscreen_quotes,
    filter_remove_leading_dashes, filter_fix_whitespace,
    filter_remove_duplicates, filter_merge_duplicates, filter_merge_short,
    filter_reduce_lines, filter_collapse_paint_on,
    shift_timestamps, stretch_timestamps, two_point_sync,
    # ⚠️ retime_subtitles was MISSING until 2026-08-08 and it is the CORE of
    # Smart Sync — _retime() called it, hit NameError, the global crash guard
    # swallowed it to keep the app alive, and the Re-time button silently did
    # nothing. A whole feature dead with no visible error. Found by an
    # undefined-name sweep, not by reading the code.
    retime_subtitles,
    BUILTIN_AD_PATTERNS,
    # Names database (optional)
    load_names_db, unload_names_db, is_names_db_loaded,
    is_names_db_available, get_names_db_count,
    NAMES_DB_DIR, NAMES_DB_URLS,
)
# ⚠️ smart_sync now runs in the ISOLATED ENGINE (a dedicated venv), not in this
# process — same signature, same return shape. The Suite must not import whisperx or
# torch into its own interpreter, and must never install them into the user's Python.
# See modules/whisper_engine.py for why. The in-process implementation still lives in
# modules/smart_sync.py; the worker imports and runs THAT, so there is one algorithm,
# not a fork.
from .whisper_client import smart_sync
from .waveform_timeline import WaveformTimeline
from .gpu import (detect_closed_captions, detect_cc_types,
                   extract_closed_captions_to_srt)
from .subtitle_ocr import ocr_bitmap_subtitle
# ⚠️ Also missing until 2026-08-08. Used by Smart Sync's _do_backup() to write
# the pre-sync snapshot — inside a try/except, so the failure was caught and
# the backup simply never appeared. Paired with the retime_subtitles bug above,
# Smart Sync could neither retime nor protect the file it was about to retime.
from .subtitle_ocr import write_srt_file

try:
    from tkinterdnd2 import DND_FILES
    HAS_DND = True
except ImportError:
    HAS_DND = False


def install_cue_sort(tree, cues_getter):
    """Wire VIEW-ONLY column sorting onto a subtitle-editor cue tree.

    The tree's row iids ARE the cue indices (iid == str(index)), so sorting only
    reorders the *displayed* rows via tree.move() — the underlying cues list is
    never touched and stays in timeline order. Clickable headers:
        #          → reset to timeline order
        Timestamp  → sort by duration  (toggles asc/desc)
        Text       → sort by length    (toggles asc/desc; clusters junk cues at top)
    Deletes/edits still map iid→cue correctly and saving re-numbers, so the whole
    workflow is: sort → select the junk → delete → done. No re-sort, no restamp.
    """
    state = {"key": "timeline", "reverse": False}
    keyfns = {"length": cue_char_len, "duration": cue_duration_ms}

    def apply(key, toggle=True):
        cues = cues_getter() or []
        if key == "timeline":
            state["key"], state["reverse"] = "timeline", False
            order = list(range(len(cues)))
        else:
            if toggle:
                state["reverse"] = (not state["reverse"]) if state["key"] == key else False
                state["key"] = key
            order = sorted(range(len(cues)),
                           key=lambda i: keyfns[key](cues[i]),
                           reverse=state["reverse"])
        for pos, idx in enumerate(order):
            try:
                tree.move(str(idx), "", pos)
            except Exception:
                pass
        arrow = " ▾" if state["reverse"] else " ▴"
        tree.heading("num",  text="#" + (arrow if state["key"] == "timeline" else ""))
        tree.heading("time", text="Timestamp" + (arrow if state["key"] == "duration" else ""))
        tree.heading("text", text="Text" + (arrow if state["key"] == "length" else ""))

    tree.heading("num",  command=lambda: apply("timeline"))
    tree.heading("time", command=lambda: apply("duration"))
    tree.heading("text", command=lambda: apply("length"))


# Words to exclude — common short caps, pronouns, roman numerals
_CAPS_EXCLUDE = {'OK', 'I', 'A', 'TV', 'AM', 'PM', 'II', 'III',
                 'IV', 'VI', 'VII', 'VIII', 'IX', 'XI', 'XII',
                 'DJ', 'MC', 'ID'}
_CAPS_TAG_RE = re.compile(r'<[^>]+>')
_CAPS_RE = re.compile(r'\b([A-Z]{2,})\b')          # 2+ uppercase letters, no digits


def _name_case(s):
    """Normalise a selected name to the case a name is actually written in.

    ⚠️ WITHOUT THIS, THE FEATURE IS USELESS FOR ITS MAIN USE CASE. filter_fix_caps
    reproduces a custom name EXACTLY as stored, and the whole point of adding one
    is that you are looking at an ALL CAPS subtitle — so the obvious gesture,
    selecting "GRACE" out of "GRACE, COME HERE!", stores "GRACE" and the line
    stays shouting. Measured 2026-08-07:

        stored "Grace" -> "Grace, come here!"     what you wanted
        stored "GRACE" -> "GRACE, come here!"     what you would have got
        stored "grace" -> "grace, come here!"

    Only normalises when the selection is UNIFORMLY cased. Mixed case is assumed
    deliberate, so "McKay", "DeAngelo" and "van Helsing" are left exactly alone —
    guessing at those does more harm than leaving them.
    """
    if not s or not (s.isupper() or s.islower()):
        return s
    out = []
    for w in s.split(' '):
        if not w:
            continue
        w = w[:1].upper() + w[1:].lower()
        # Irish O' — common enough in subtitles to be worth the one rule.
        w = re.sub(r"^(O')(\w)", lambda m: m.group(1) + m.group(2).upper(), w)
        out.append(w)
    return ' '.join(out)


def paste_over_selection(event):
    """Make paste REPLACE the selection in a tk.Text, the way every other
    editor does.

    ⚠️ TK'S Text WIDGET DOES NOT DO THIS BY DEFAULT — it inserts at the cursor
    and leaves the selected text alone. Measured 2026-08-07: select "hello" in
    "hello world", paste "PASTED", and Tk gives you

        'helloPASTED world'      <- tk.Text   (wrong, and surprising)
        'PASTED world'           <- ttk.Entry (correct)

    So only the multi-line cue editor is affected; every Entry in the app is
    already fine. Tony hit it typing corrections into a cue.

    Bound to <<Paste>>, which is the virtual event BOTH Ctrl+V and the
    right-click menu route through — binding the keystroke instead would miss
    the menu, and binding both risks pasting twice.

    Returns "break" so the class binding does not then insert a second copy.
    """
    w = event.widget
    try:
        if w.tag_ranges('sel'):
            w.delete('sel.first', 'sel.last')
    except Exception:
        pass
    try:
        w.insert('insert', w.clipboard_get())
    except Exception:
        pass          # empty or non-text clipboard — leave the widget alone
    return "break"


def _match_case(src, repl):
    """Give `repl` the capitalisation of the text it is replacing."""
    if src.isupper() and len(src) > 1:
        return repl.upper()
    if src[:1].isupper():
        return repl[:1].upper() + repl[1:]
    return repl


def replace_word(text, word, repl, count=0, exact=False):
    """Replace WHOLE-WORD occurrences of `word`. count=0 means all.

    ⚠️ THE SPELL CHECKER USED TO DO THIS WITH str.find() AND str.replace(),
    i.e. plain substring matching, and it corrupted text. The scanner only ever
    reports whole words, so the trap is a real word that also sits INSIDE a
    longer word earlier in the same line — which is precisely what names do:

        "Anastasia met Ana."  fixing Ana->Anna   gave  "Annastasia met Ana."
        "Vanya, this is Van." fixing Van->Vance  gave  "Vanceya, this is Van."

    Note both failures at once: it mangled a word that was never flagged AND
    left the actual error untouched. Replace All was worse — str.replace()
    across every cue in the file, so one click could chew through the lot.

    Apostrophes count as word characters, or "dont" would half-match inside
    "don't". Matching is case-insensitive but the replacement inherits the case
    of what it replaced, so "Teh"->"The" and "WONT"->"WON'T" come out right
    instead of flattening a line's capitalisation.

    ⚠️ exact=True IS REQUIRED FOR RECASING and only for that. Fixing "hirst" ->
    "Hirst" the ordinary way is a no-op with a hole in it: the pattern also
    matches the "Hirst" that is ALREADY correct, and _match_case then rewrites
    it to itself. In a cue reading "Hirst said hirst" the count=1 replace is
    spent on the correct one and the broken one survives — while the scanner
    moves on, so it is never offered again. exact=True matches case-sensitively
    and inserts `repl` verbatim, so only the wrong spellings are touched.
    """
    pat = re.compile(r"(?<![A-Za-z'])" + re.escape(word) + r"(?![A-Za-z'])",
                     0 if exact else re.I)
    if exact:
        return pat.sub(lambda m: repl, text, count=count)
    return pat.sub(lambda m: _match_case(m.group(0), repl), text, count=count)


def scan_allcaps_words(cues, known_caps=()):
    """Pure scan: return (indices, details) for cues containing ALL CAPS words.

    Skips the common-short-word list (_CAPS_EXCLUDE) plus anything in
    *known_caps* — normally `app.custom_cap_words`, the words Tony has
    confirmed the casing of.

    ⭐ Tony, 2026-09-20: *"being able to add acronyms to the dictionary. Right
    now they show up as all caps which they should but if they were in the
    dictionary, could we exclude them somehow?"* Measured on his 93-episode
    Lucifer REMUX run: **79% of ALL-CAPS hits are acronyms or names**, and
    `LAPD` alone (136 hits) is 27% of every ALL-CAPS row in the show. Ten
    entries kill 54% of them.

    ⚠️⚠️ THE MATCH IS CASE-SENSITIVE AND THAT IS THE WHOLE POINT. `_CAPS_RE`
    only ever yields `[A-Z]{2,}`, so a word only matches *known_caps* if Tony
    stored it in CAPS. That is exactly right:

        stored "LAPD"   -> "LAPD" in a cue is correct     -> skip it
        stored "Jimmy"  -> "JIMMY" in a cue is SHOUTING   -> still flag it

    A case-insensitive test would silence the second one, and lowercasing
    `JIMMY` back to `Jimmy` is precisely the job this pane exists to feed.
    ⭐ Real numbers, measured across 300 of Tony's mixed-case subtitle files —
    Jimmy Neutron alone carries `JIMMY` 60x shouted against `Jimmy` 359x in
    Title case, `SHEEN` 35 vs 117, `CARL` 27 vs 151. A `.lower()` comparison
    would have silenced 122 genuine shouts in one show to save teaching three
    names. ⛔ Do not "fix" this into a case-insensitive comparison.

    ⚠️ `known_caps` is OPTIONAL so the five existing callers keep working
    unchanged; each passes the user list explicitly. A default of `app`-lookup
    would have made this function impure and untestable — see the note below
    about it having no side effects, which is load-bearing.

    ⚠️ THE PERIOD-ADJACENCY CHECK WAS REMOVED 2026-08-06, and it matters.
    The old code skipped any match with a '.' immediately before or after it, to
    avoid flagging acronyms like U.S. / U.K. Measured: the regex is
    ``\\b([A-Z]{2,})\\b``, and a dotted acronym is single letters separated by
    periods — so U.S., U.K., F.B.I. and U.S.A. produce NO MATCH in the first
    place. The check therefore protected against nothing, while silently dropping
    every caps word at the END OF A SENTENCE:

        "Go to the HOSPITAL now."   ->  flagged
        "He went to the HOSPITAL."  ->  MISSED

    On UK-style SDH, where most lines end in a period, that was a large blind spot
    in the exact tool being used to catch what the filter leaves behind. Cost of
    removing it: a real acronym written without periods and followed by a period
    ("Call the USA.") now gets flagged. That's one glance to dismiss, against
    missing genuine words — recall over precision, on a review tool.

    Deliberately has NO side effects and touches no widget — the caller decides
    what to do with the result. It used to paint the Treeview directly and keep
    its findings in a local, which is why the highlighting vanished the moment
    anything rebuilt the tree. See refresh_tree(). (2026-08-06)
    """
    skip = _CAPS_EXCLUDE | set(known_caps or ())
    indices = set()
    details = {}
    for i, cue in enumerate(cues):
        text = _CAPS_TAG_RE.sub('', cue['text'])
        for m in _CAPS_RE.finditer(text):
            word = m.group(1)
            if word in skip:
                continue
            indices.add(i)
            details.setdefault(i, set()).add(word)
    return indices, details


def count_cues_with_word(cues, bad):
    """How many cues contain whole-word *bad*.

    ⭐ Used to put the NUMBER in the menu label — "Change all 7" rather than a
    bare "Change all". Tony, 2026-10-02, asked for a change-everywhere option;
    showing the count up front is what keeps it a choice rather than a leap.
    ⚠️ Same matching rule as apply_word_fix, by construction — it calls it.
    """
    if not bad:
        return 0
    n = 0
    for c in cues or ():
        new, why = apply_word_fix(c.get('text') or '', bad, bad + '\x00')
        if why is None:
            n += 1
    return n


def apply_word_fix(text, bad, good):
    """Replace whole-word *bad* with *good* in *text*. (new_text, reason).

    `reason` is None on success, otherwise a short string saying why nothing
    was changed — the caller shows it in its status bar.

    ⚠️⚠️ THE ONE PLACE THIS SUBSTITUTION LIVES. Both the OCR review pane and the
    Subtitle Editor offer "Change X → Y", and `add_user_word` three hundred
    lines up carries the scar from exactly this shape: *"They were written
    separately first, which is how the same word ends up known in one pane and
    unknown in the other."* ⛔ Do not inline a second regex.

    ⚠️ WHOLE WORDS, CASE-SENSITIVELY. 'hirst' must not match inside
    'Hirstwood'; and a case-insensitive replace would rewrite the occurrences
    that are ALREADY correct, which is the thing a caps fix exists to protect.

    ⛔⛔ REFUSES any substitution that changes the word count. `balance_lines`
    in the Whisper cue path silently DELETED WORDS and was caught only by
    asserting words_in == words_out. A rewrite that quietly loses a word is
    worse than no feature at all.
    """
    if not text or not bad or good is None or bad == good:
        return text, "nothing to change"
    new = re.sub(r'(?<!\w)' + re.escape(bad) + r'(?!\w)',
                 good.replace('\\', '\\\\'), text)
    if new == text:
        return text, f'"{bad}" not found in that cue'
    if len(new.split()) != len(text.split()):
        return text, "refused — that change would alter the word count"
    return new, None


def drop_recurring_words(cues, errors_by_cue, min_hits=3):
    """Drop 'misspellings' that recur often enough to be proper nouns.

    A real typo is a one-off — OCR misreads `believes` as `beheves` once. A
    character name the dictionary has never heard of appears all episode. So
    the count IS the signal, and it needs no name list to work on a show
    nobody has ever catalogued.

    ⭐ Measured 2026-09-18 on Lucifer S01E01: 53 flagged cues -> 30 (-43%).
    Re-measured 2026-09-19 on Daredevil S01E09: 76 -> 35 (-54%). Survivors are
    the genuine catches (`cohapsed`, `beheves`, `decken`, `overthelast`);
    what goes is Amenadiel, Mazikeen, Urich, Healy.

    ⚠️ Counts occurrences across the WHOLE cue list, not per cue — three
    mentions anywhere in the episode is the test. Case-insensitive, because
    a name is still a name at the start of a sentence.

    ⚠️ Returns NEW structures; never mutates the caller's. The spell scan's
    own `spell_error_indices` set is owned by the editor and is still used by
    the main tree, which does not want this filter applied.

    Pure and module level so it is testable without pyspellchecker — the
    expensive half (run_spell_highlight_scan) needs the dictionary, this half
    does not, and this is the half with the judgement in it.
    """
    if not errors_by_cue:
        return set(), {}
    counts = {}
    for cue in cues:
        clean = re.sub(r'<[^>]+>|\{\\[^}]+\}|♪', '', cue.get('text') or '')
        # ⚠️ Hyphenated words count WHOLE as well ("Ker-rah" -> "kerrah"),
        # because the spell scan now reports them whole — see WORD_RE. Counted
        # only by part, a compound could never reach min_hits.
        tokens = re.findall(r"[A-Za-z]+", clean) + [
            m.replace('-', '') for m in re.findall(r"[A-Za-z]+(?:-[A-Za-z]+)+",
                                                   clean)]
        for w in tokens:
            lw = w.lower()
            counts[lw] = counts.get(lw, 0) + 1
    def _root(w):
        # ⚠️ Strip the possessive BEFORE the non-letters, or "Owlsley's"
        # normalises to "owlsleys" and never matches the "owlsley" counted in
        # the text — so every name survives the filter in its possessive form,
        # which is the form names most often appear in.
        return re.sub(r"[^A-Za-z]", '', re.sub(r"'s$", '', w, flags=re.I)).lower()

    kept_details = {}
    for idx, words in errors_by_cue.items():
        survivors = [w for w in words if counts.get(_root(w), 0) < min_hits]
        if survivors:
            kept_details[idx] = survivors
    return set(kept_details), kept_details


# ⚠️ The word must START lowercase — that is what makes this specific. A
# capital appearing INSIDE a word is not English; it is a character the OCR
# read in the wrong case. "McDonald" and "O'Brien" begin with a capital and so
# can never match, which is why there is no exception list for them.
_MIDCAP_RE = re.compile(r"\b([a-z]+[A-Z][a-zA-Z']*)\b")

# ⚠️ Genuine mid-word capitals, all of them brand names. Short list on purpose:
# every entry here is a hole in the detector, so it earns its place only when
# the word actually turns up in dialogue.
_MIDCAP_OK = frozenset({
    'iPhone', 'iPhones', 'iPad', 'iPads', 'iTunes', 'iPod', 'iPods', 'iMac',
    'eBay', 'YouTube', 'iCloud', 'iMessage', 'eSports', 'iOS', 'LaCroix',
})


def cue_midword_capital(cue):
    """The word carrying a capital letter inside it, or None.

    ⭐⭐ THE HIGHEST-PRECISION OCR SIGNAL IN THE PANE. Measured 2026-09-19
    across 40 Lucifer episodes (39,684 cues): 16 hits, 15 of them real —

        lI  x7  -> I     "lI can't hide you"   (a spurious l on a capital I)
        sO  x5  -> So    "sO many questions"
        hO      -> no    iS -> is    eX -> ex

    ⚠️ It catches what BOTH other detectors miss, which is why it is worth
    having separately. "hO" is not all-caps, so the ALL-CAPS rule skips it;
    "ho" is in the dictionary, so the speller passes it. It sat in
    "SO hO more games" — two errors in one cue — invisible to everything.

    ⭐ It also needs no dictionary at all, so unlike the spelling highlight it
    still works when pyspellchecker is missing.

    ⚠️ Rarer than anything else here (0.4 per episode, against ~10 colons),
    so by the pane's rarity precedence it outranks them — see the tags tuple
    in _refresh_row. It shares the SPELLING colour rather than taking a new
    one: both mean "a word in this cue is wrong", and the Note column already
    says which is which (`cap: lI` vs `sp: beheves`). A new background for a
    signal that is not semantically new is how a palette fills up with
    distinctions nobody asked for.
    """
    text = _CAPS_TAG_RE.sub('', cue.get('text') or '')
    for m in _MIDCAP_RE.finditer(text):
        if m.group(1) not in _MIDCAP_OK:
            return m.group(1)
    return None


# ⚠️ The word must START lowercase — that is what makes this specific. A
# capital appearing INSIDE a word is not English; it is a character the OCR
# read in the wrong case. "McDonald" and "O'Brien" begin with a capital and so
# can never match, which is why there is no exception list for them.
_MIDCAP_RE = re.compile(r"\b([a-z]+[A-Z][a-zA-Z']*)\b")

# ⚠️ Genuine mid-word capitals, all of them brand names. Short list on purpose:
# every entry here is a hole in the detector, so it earns its place only when
# the word actually turns up in dialogue.
_MIDCAP_OK = frozenset({
    'iPhone', 'iPhones', 'iPad', 'iPads', 'iTunes', 'iPod', 'iPods', 'iMac',
    'eBay', 'YouTube', 'iCloud', 'iMessage', 'eSports', 'iOS', 'LaCroix',
})


def cue_midword_capital(cue):
    """The word carrying a capital letter inside it, or None.

    ⭐⭐ THE HIGHEST-PRECISION OCR SIGNAL IN THE PANE. Measured 2026-09-19
    across 40 Lucifer episodes (39,684 cues): 16 hits, 15 of them real —

        lI  x7  -> I     "lI can't hide you"   (a spurious l on a capital I)
        sO  x5  -> So    "sO many questions"
        hO      -> no    iS -> is    eX -> ex

    ⚠️ It catches what BOTH other detectors miss, which is why it is worth
    having separately. "hO" is not all-caps, so the ALL-CAPS rule skips it;
    "ho" is in the dictionary, so the speller passes it. It sat in
    "SO hO more games" — two errors in one cue — invisible to everything.

    ⭐ It also needs no dictionary at all, so unlike the spelling highlight it
    still works when pyspellchecker is missing.

    ⚠️ Rarer than anything else here (0.4 per episode, against ~10 colons),
    so by the pane's rarity precedence it outranks them — see the tags tuple
    in _refresh_row. It shares the SPELLING colour rather than taking a new
    one: both mean "a word in this cue is wrong", and the Note column already
    says which is which (`cap: lI` vs `sp: beheves`). A new background for a
    signal that is not semantically new is how a palette fills up with
    distinctions nobody asked for.
    """
    text = _CAPS_TAG_RE.sub('', cue.get('text') or '')
    for m in _MIDCAP_RE.finditer(text):
        if m.group(1) not in _MIDCAP_OK:
            return m.group(1)
    return None


def _spell_word_re():
    """The one word-splitting regex used for spelling, from spell_checker.

    ⚠️ Imported lazily by function rather than at module top: spell_checker
    pulls in tkinter.messagebox and this module is imported by headless code
    paths and by the test suite. A top-level import would drag a GUI dependency
    into places that have no display.
    ⛔ Do not paste a local copy of the pattern back in — three copies is how
    the curly-apostrophe bug survived. See WORD_RE in spell_checker.py.
    """
    from .spell_checker import WORD_RE
    return WORD_RE


def rescan_spell_state(app, parent, cues, indices, words, name_fixes,
                       extra_known=()):
    """Re-derive the spelling highlight from the CURRENT cues, in place.

    ⭐⭐ THE FIX FOR BOTH OF TONY'S 2026-09-26 SYMPTOMS, and it is deliberately
    a plain module-level function rather than a closure inside refresh_tree —
    so it can be DRIVEN BY A TEST. The closure version could only ever be
    inspected through the AST, and an AST check is exactly what went green over
    an OCR helper that raised NameError on every cue the day before.

    `indices`, `words` and `name_fixes` are the editor's live containers and are
    updated IN PLACE, because the tree-painting code closes over them.

    ⚠️ RETURNS FALSE AND CHANGES NOTHING when the spell checker is unavailable.
    Wiping the row colours because a package is missing would read as "your file
    is clean now" — a lie in the one direction that costs the user work. This
    holds because run_spell_highlight_scan's `quiet` path returns BEFORE it
    clears `indices`; that ordering is load-bearing here and is asserted in
    tests/test_spell_highlight_live.py rather than trusted.
    """
    from .spell_checker import run_spell_highlight_scan
    fresh_names = {}
    fresh = run_spell_highlight_scan(app, parent, cues, indices,
                                     name_fixes=fresh_names, quiet=True,
                                     extra_known=list(extra_known))
    if fresh is None:
        return False
    words.clear()
    words.update(fresh)
    name_fixes.clear()
    name_fixes.update(fresh_names)
    return True


def add_user_word(app, word, as_name=False):
    """Teach the user dictionary a word. Returns True if anything changed.

    ⚠️⚠️ THE ONE PLACE THESE RULES LIVE. There are now two doors into the
    dictionary — the Spell Check dialog's "Add to Dict" / "Add as Name"
    buttons, and the OCR review pane's right-click menu. They were written
    separately first, which is how the same word ends up known in one pane and
    unknown in the other, and how a user concludes the dictionary is broken.
    Both call this. ⛔ Do not reimplement it a third time.

        custom_spell_words   case-INSENSITIVE  — "stop flagging this"
        custom_cap_words     CASE-SENSITIVE    — the record of how the proper
                                                 noun is really written, which
                                                 is the whole point of storing
                                                 a corrected form rather than
                                                 the OCR's. It also shields the
                                                 word from the Fix ALL CAPS
                                                 filter.

    ⚠️ A name goes into BOTH lists. custom_cap_words alone would keep it
    correctly-cased and still flagged as a misspelling.

    ⚠️ Saves only when something actually changed — save_preferences writes two
    prefs stores (the 3.19.3 split), so a no-op re-add should not cost two file
    writes on every right-click.

    ⚠️ Does NOT touch any cue. The caller may have a correction to apply; this
    function only records that a word is legitimate.
    """
    changed = False
    if as_name:
        # ⚠️⚠️ THE NAMES DB IS A SEPARATE LOOKUP and the OCR suspect check reads
        # ONLY it — not custom_cap_words. Without this line, "Add as a name"
        # silences the spell flag and leaves check_confusions still proposing
        # "Lorne -> Lome?" forever, which is precisely the dead end Tony hit on
        # 2026-09-29. Teaching a name must teach every checker that asks.
        try:
            from .subtitle_filters import add_user_name
            add_user_name(word)
        except Exception:
            pass        # advisory; never lose the dictionary add itself
    if as_name and word not in app.custom_cap_words:
        app.custom_cap_words.append(word)
        changed = True
    if word.lower() not in [x.lower() for x in app.custom_spell_words]:
        app.custom_spell_words.append(word)
        changed = True
    if changed:
        app.save_preferences()
    return changed


def has_srt_tag(raw, tag):
    """True if `raw` is wrapped in <tag>…</tag> exactly (ignoring outer space)."""
    core = (raw or '').strip()
    return (bool(core)
            and core.startswith(f'<{tag}>')
            and core.endswith(f'</{tag}>'))


def toggle_srt_tag(raw, tag):
    """Wrap `raw` in <tag>…</tag>, or unwrap it if already wrapped.

    Module-level and pure so it can be tested — the caller is buried in a
    nested closure inside the tree-edit handler, where nothing is reachable.

    ⚠️ Surrounding whitespace stays OUTSIDE the tag. Wrapping it in produces
    "<i> word </i>", which renders with stray spaces inside the italics.

    Only <i>/<b>/<u> matter here: the editor normalises everything to SRT on
    save (.ass/.vtt are converted on load), so there is no ASS {\\i1} variant.
    """
    open_t, close_t = f'<{tag}>', f'</{tag}>'
    if not raw or not raw.strip():
        return raw
    lead = raw[:len(raw) - len(raw.lstrip())]
    trail = raw[len(raw.rstrip()):]
    core = raw.strip()
    if core.startswith(open_t) and core.endswith(close_t):
        return lead + core[len(open_t):-len(close_t)] + trail
    return f'{lead}{open_t}{core}{close_t}{trail}'


def _vtt_to_srt(vtt_text):
    """Native WebVTT → SRT text. Robust where ffmpeg's demuxer silently emits an EMPTY
    file: HLS/broadcast .vtt with an `X-TIMESTAMP-MAP` header, BOM, CRLF, missing cue IDs,
    or cue-setting suffixes on the timestamp line. Keeps <i>/<b>/<u> (SRT-valid), strips
    other WebVTT tags (<c...>, <00:00:00.000>, etc.)."""
    import re as _re
    text = (vtt_text or "").replace("\r\n", "\n").replace("\r", "\n")
    ts = _re.compile(r"(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*"
                     r"(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})")

    def _fmt(h, m, s, ms):
        return f"{int(h or 0):02d}:{int(m):02d}:{int(s):02d},{int(ms):03d}"

    lines = text.split("\n")
    cues, i = [], 0
    while i < len(lines):
        m = ts.search(lines[i])
        if not m:
            i += 1
            continue
        start = _fmt(m.group(1), m.group(2), m.group(3), m.group(4))
        end = _fmt(m.group(5), m.group(6), m.group(7), m.group(8))
        i += 1
        body = []
        while i < len(lines) and lines[i].strip() != "":
            ln = _re.sub(r"</?c[^>]*>|<\d{2}:\d{2}:\d{2}[.,]\d{3}>|</?v[^>]*>", "", lines[i])
            ln = _re.sub(r"<(?!/?[biu]\b)[^>]*>", "", ln)  # drop non-i/b/u tags
            body.append(ln.rstrip())
            i += 1
        if body:
            cues.append((start, end, "\n".join(body).strip("\n")))
    return "\n".join(f"{n}\n{s} --> {e}\n{txt}\n" for n, (s, e, txt) in enumerate(cues, 1))


# ── OCR review: advisory flags ───────────────────────────────────────────────
# Characters that essentially never occur in real subtitle text but are classic
# Tesseract misreads. MEASURED 2026-09-13 against 135,847 real cues from 250
# library .srt files: 10 hits total, all of them '¤' (0.007%).
#
# ⚠️ '<' and '>' were candidates and measured ZERO — but that is a property of
# THIS library (the subtitle filters strip markup), not of subtitles generally,
# where <i> is ordinary. OCR cannot emit them either, so they buy nothing and
# were dropped rather than shipped on a misleading zero.
_OCR_JUNK_CHARS = set('|\\~^¤¶×÷_{}')

# "Almost no letters" — strips everything except alphanumerics to spot OCR
# noise fragments. MEASURED: 24 of 135,847 real cues (0.018%), e.g. 'I...'.
_ALNUM_RE = re.compile(r'[^0-9A-Za-zÀ-ÿ]')

# OCR review list filters. ⚠️ These are a VIEW the user chooses, not the tool
# deciding what to show — the propose-never-filter rule in
# docs/OCR_REVIEW_PANE.md is about the tool hiding cues on its own initiative.
# Whenever a filter is active the count label says "showing N of M", because a
# filtered list that looks like the whole list is how you conclude a cue does
# not exist when it is merely out of view.
FILTER_ALL = 'All cues'
FILTER_FLAGGED = 'Flagged only'
FILTER_EMPTY = 'Empty only'
FILTER_EDITED = 'Edited only'
FILTER_MUSIC = 'Music only'
FILTER_COLON = 'Colons only'
OCR_FILTERS = (FILTER_ALL, FILTER_FLAGGED, FILTER_MUSIC, FILTER_COLON,
               FILTER_EMPTY, FILTER_EDITED)


def cue_passes_ocr_filter(cue, mode):
    """Does `cue` belong in the list under `mode`? Module level to stay testable."""
    if mode == FILTER_FLAGGED:
        return flag_ocr_cue(cue)[0] is not None
    if mode == FILTER_EMPTY:
        return not (cue.get('text') or '').strip()
    if mode == FILTER_EDITED:
        return bool(cue.get('edited'))
    if mode == FILTER_COLON:
        # ⚠️ Like music: a highlight, NOT part of FILTER_FLAGGED. A surviving
        # colon is usually a long speaker label that was correctly left alone.
        return cue_has_colon(cue)
    if mode == FILTER_MUSIC:
        # ⚠️ Deliberately NOT part of FILTER_FLAGGED — see cue_has_music.
        # Music cues are ~28% of a musical episode; folding them into the
        # flagged view would bury the actual problems.
        return cue_has_music(cue)
    return True          # FILTER_ALL and anything unrecognised: show it


_MUSIC_CHARS = '♪♫♩♬'


def cue_has_music(cue):
    """True if the cue contains a music-note glyph.

    ⭐ Tony, 2026-09-13: "The mechanism to catch the music notes works really
    well but it's not 100%. If lines were highlighted that contain music notes,
    it would be easier to spot errors."

    ⚠️⚠️ THIS IS A HIGHLIGHT, NOT A FLAG, and the distinction is load-bearing.
    Music cues are COMMON — 228 of 822 cues (28%) in Glee S01E01. Routing them
    through flag_ocr_cue would fill "Flagged only" with a quarter of the file
    and destroy the one view that makes real problems findable. A flag means
    "something may be wrong here"; this means "here is where to look".

    So it gets its own visual channel: the row's TEXT COLOUR, leaving the
    background free for an actual flag. A cue that is both musical and suspect
    shows both at once instead of one hiding the other.
    """
    return any(c in _MUSIC_CHARS for c in (cue.get('text') or ''))


# ⚠️ `:(?!\d)` — a colon NOT followed by a digit. The obvious version,
# `(?<!\d):(?!\d)`, also demands a non-digit BEFORE it and so misses `MAN 2:`
# and `SOLDIER 3:` — numbered speaker labels, which are exactly the ones worth
# marking. Only the FOLLOWING character distinguishes a clock time (`3:45`,
# `12:30`), so only that side should be tested.
_COLON_RE = re.compile(r':(?!\d)')


def cue_has_colon(cue):
    """True if the cue contains a colon that is not part of a clock time.

    ⭐ Tony, 2026-09-13: "I've run into a few long speaker labels that didn't
    get caught which is good because they were long. That's the design and I
    don't want to change that but can we highlight : characters? When I'm
    scrolling through, they can get lost in the sea of text."

    ⚠️ A LOOK-AT-THIS, not a flag. Measured at 1 cue in 102 across the library
    — an order of magnitude too common for "Flagged only", which exists to make
    real problems findable. And a surviving colon is usually CORRECT: it is a
    long label that filter_remove_hi rightly declined to strip, which is the
    behaviour he explicitly asked not to change.

    ⚠️ Skips digit:digit so "at 3:45" and "12:30" stay quiet — those are the
    commonest colons in ordinary dialogue and flagging them would drown the
    signal he actually wants.
    """
    return bool(_COLON_RE.search(cue.get('text') or ''))


# Pref key in the 'subtitle_editor' section. True = skip the bitmap OCR prompt.
OCR_NO_CONFIRM = 'ocr_no_confirm'


def confirm_bitmap_ocr(parent, codec_label, stream_index, lang):
    """Ask before OCR'ing a bitmap stream. Returns (proceed, dont_ask_again).

    Purely informational — nothing is lost by skipping it — so it can be
    silenced. Undo lives in View → "Ask Before OCR", so the dismissal is never
    a dead end. Saying No never sets the dismissal, same rule as the strip-subs
    warning in media_processor: you don't silence a prompt by backing out of it.
    """
    dlg = tk.Toplevel(parent)
    dlg.title("Bitmap Subtitle — OCR Required")
    dlg.transient(parent)
    dlg.resizable(False, False)
    body = ttk.Frame(dlg, padding=14)
    body.pack(fill='both', expand=True)
    ttk.Label(body, wraplength=360, justify='left', text=(
        f"This subtitle stream is in {codec_label} format "
        f"(bitmap/image-based).\n\n"
        f"Stream #{stream_index} — {lang}\n\n"
        f"Bitmap subtitles cannot be edited directly. They must be converted "
        f"to text using OCR (Optical Character Recognition), which may take a "
        f"few minutes and may not be 100% accurate.\n\n"
        f"Continue with OCR?")).pack(anchor='w')

    answer = {'ok': False}
    dont_ask = tk.BooleanVar(value=False)

    def _yes(_e=None):
        answer['ok'] = True
        dlg.destroy()

    row = ttk.Frame(body)
    row.pack(fill='x', pady=(12, 0))
    ttk.Checkbutton(row, text="Don't ask again",
                    variable=dont_ask).pack(side='left')
    ttk.Button(row, text="No", command=dlg.destroy).pack(side='right')
    yes_btn = ttk.Button(row, text="Yes", command=_yes)
    yes_btn.pack(side='right', padx=(0, 6))
    dlg.bind('<Return>', _yes)
    dlg.bind('<Escape>', lambda e: dlg.destroy())

    dlg.update_idletasks()
    try:
        x = parent.winfo_rootx() + (parent.winfo_width() - dlg.winfo_width()) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - dlg.winfo_height()) // 3
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
    except Exception:
        pass
    yes_btn.focus_set()
    try:
        dlg.grab_set()      # can fail if the window isn't mapped yet
    except tk.TclError:
        pass
    parent.wait_window(dlg)
    return answer['ok'], (dont_ask.get() and answer['ok'])


def delete_cues(cues, indices):
    """Remove cues at *indices* IN PLACE and renumber. Returns how many went.

    ⭐ Tony, 2026-09-13: some HI cues survive Remove HI because OCR misread a
    bracket — `[SCREAMS]` arrives as `Iscreams]`, which no longer looks like a
    bracketed annotation to any filter. There is no rule that catches those
    reliably, so the answer is a human deleting them.

    ⚠️ Deletes in DESCENDING index order. Removing index 3 first would shift
    everything after it and the next removal would take the wrong cue — the
    classic off-by-one that silently eats a neighbour.

    ⚠️ In place (`cues[:] = kept`) because the caller holds this exact list
    object — ocr_result[0] — and rebinding a local would leave every other
    reference pointing at the old one. Same reason as drop_empty_cues.
    """
    if not cues or not indices:
        return 0
    doomed = {i for i in indices if 0 <= i < len(cues)}
    if not doomed:
        return 0
    kept = [c for i, c in enumerate(cues) if i not in doomed]
    cues[:] = kept
    for n, c in enumerate(cues, 1):
        c['index'] = n
    return len(doomed)


def index_after_delete(n_cues, indices):
    """Which cue index should be selected after deleting *indices*?

    ⭐ Tony, 2026-09-14: "if I delete a cue, it throws me back to the top of
    the file, cue 1. It should just go to the next cue in line." Deleting a
    run of junk cues means deleting, scrolling back, deleting, scrolling
    back — the tree rebuild lands on row one every time.

    Returns the post-deletion index of the cue that FOLLOWED the last one
    removed, so the list carries on where the reviewer was. Deleting the tail
    lands on the new last cue; deleting everything returns None.

    ⚠️ All deleted indices are below `follow` by construction (follow is
    max+1), so the survivor's new position is simply `follow - len(deleted)` —
    it shifts down by exactly the number removed before it. Working that out
    by counting survivors in a loop is the same answer with more places to
    make an off-by-one.
    """
    doomed = sorted({i for i in indices if 0 <= i < n_cues})
    if not doomed:
        return None
    remaining = n_cues - len(doomed)
    if remaining <= 0:
        return None
    follow = doomed[-1] + 1
    if follow >= n_cues:          # the tail went; land on the new last cue
        return remaining - 1
    return follow - len(doomed)


def is_blank_frame(cue):
    """True when this cue had NO INK on the frame — nothing was ever there.

    ⭐⭐ THE DISTINCTION THE REVIEW PANE TURNS ON. "Empty" is two different
    events wearing one face:

      * the frame was blank (a hold/transition frame). Nothing lost. Common.
      * a bitmap WAS rendered and Tesseract returned nothing anyway. That is a
        line of dialogue which will silently not exist in the finished .srt —
        no error, no warning, discoverable only by watching the episode.

    subtitle_ocr separates them at the source: every blank exit returns
    img_path=None, while the OCR-failed path has already written its bitmap to
    disk. So `empty and no img` is safe to discard, and `empty and has img` is
    the one that must never be swept away with it.

    ⚠️ Falls back to "not blank" when 'blank' is absent (a cue from an older
    run, or a non-review list). Erring toward KEEPING is the safe direction.
    """
    if (cue.get('text') or '').strip():
        return False
    if 'blank' in cue:
        return bool(cue['blank'])
    return not cue.get('img')


def drop_empty_cues(cues, blank_only=True):
    """Remove textless cues IN PLACE and renumber. Returns how many went.

    ⚠️⚠️ By default drops ONLY blank frames (see is_blank_frame), never an
    empty cue whose bitmap had ink — that is a real missing line, and sweeping
    it out restores exactly the invisibility this pane exists to remove.
    Pass blank_only=False for the old indiscriminate behaviour.

    ⚠️ In place (`cues[:] = kept`) because the caller holds this exact list
    object — ocr_result[0] — and rebinding a local would leave every other
    reference pointing at the old one.

    ⚠️ Order is preserved: a filtered rebuild of the list keeps original
    sequence, and 'index' is renumbered 1..N afterwards so the # column stays
    contiguous. Nothing here touches 'img', so bitmaps are untouched for the
    cues that remain.
    """
    before = len(cues)
    if blank_only:
        kept = [c for c in cues if not is_blank_frame(c)]
    else:
        kept = [c for c in cues if (c.get('text') or '').strip()]
    cues[:] = kept
    for n, c in enumerate(cues, 1):
        c['index'] = n
    return before - len(cues)


def ocr_suspect_words(text, ocr_ignore=()):
    """[(word, suggestion), ...] the OCR suspect checks would flag in *text*.

    ⚠️⚠️ THE ONE PLACE THIS QUESTION IS ASKED. flag_ocr_cue() takes the first
    hit for the Note column; the review pane's right-click menu takes the whole
    list to build its "this is a name" actions. Before this existed the menu had
    no way to know which word the note was about, and the only alternative was
    parsing "Lorne -> Lome?" back apart — i.e. a second implementation that can
    disagree with the first about what is suspect. ⛔ Do not reimplement it.

    Order is PRIORITY order and is load-bearing: flag_ocr_cue reports hits[0],
    so the one-substitution check must stay first. It is the highest-precision
    of the three (measured ~1 in 209 cues, nearly all genuine).

    *ocr_ignore* is the per-episode dismiss list — words Tony has said are fine
    for this file without teaching them globally. Compared case-insensitively,
    matching how review_ignore works for the spell checker.
    """
    from .ocr_suspect import (check_confusions, splits_into_words, words_of,
                              wrongly_lowercased, lowercase_tokens,
                              check_digit_letter_confusion)
    from .subtitle_filters import get_names_db
    skip = {w.lower() for w in (ocr_ignore or ())}
    out = []
    # 1. One OCR substitution from a real word (Iike -> like).
    # ⚠️ The names DB is what keeps this precise — without it the check
    # "corrects" real surnames into other words via rn->m (Arnie -> Amie).
    for w, fix in check_confusions(text, get_names_db()):
        if w.lower() not in skip:
            out.append((w, fix))
    # 1b. A letter standing in for the digit 1 inside a number (I,000 -> 1,000).
    # ⚠️ Sits HIGH in the order on purpose: measured at ZERO false positives
    # over 216,455 library cues, which makes it the most trustworthy check
    # here, and flag_ocr_cue() reports hits[0]. ⚠️ It must stay BELOW
    # check_confusions, whose hit is the more informative one when both fire.
    for w, fix in check_digit_letter_confusion(text):
        if w.lower() not in skip:
            out.append((w, fix))
    # 2. Two words run together where the bitmap lost the space.
    for w in words_of(text):
        if w.lower() in skip:
            continue
        run = splits_into_words(w)
        if run:
            out.append((w, run))
    # 3. ⭐ A lowercased acronym. Tony, 2026-09-13: "I'd rather have them
    # flagged and be right than not flagged and be wrong." Fix ALL CAPS
    # lowercases what it does not recognise, and on a shouted line an
    # acronym is exactly that: "NASA and NORAD." -> "NASA and norad."
    # ⚠️ An exact wordlist lookup (416 entries), not a heuristic — 0 false
    # positives against ordinary words, including the near-misses that
    # broke the first cut (english, monday, paris, china, march).
    for w in lowercase_tokens(text):
        if w.lower() in skip:
            continue
        caps = wrongly_lowercased(w)
        if caps:
            out.append((w, caps))
    return out


def flag_ocr_cue(cue, ocr_ignore=()):
    """Advisory review flag for one OCR cue. Returns (tag, reason) or (None,'').

    ⚠️⚠️ PROPOSES, NEVER FILTERS. Every cue stays in the list; a flag only
    colours the row and fills the Note column. Hiding a cue Tony would have
    caught is the one unforgivable failure here (docs/OCR_REVIEW_PANE.md).

    ⚠️ Deliberately small. A heuristic that fires on good text trains you to
    ignore the column, which is worse than not having one. Measured against
    135,847 real cues from 250 library .srt files on 2026-09-13:
        junk chars  10 hits (0.007%)   all '¤'
        few letters 24 hits (0.018%)   e.g. 'I...'
    Combined ≈ 1 false positive per 4,000 cues.

    Module level on purpose: it is pure logic and must stay testable. Burying
    it in the monitor's closure would have made it unverifiable, which is
    exactly how an unmeasured band ships.
    """
    text = (cue.get('text') or '')
    if not text.strip():
        # ⭐ Highest-value check in the file — but only for the half of it that
        # is actually a failure. A blank frame is normal and gets dropped; a
        # frame that HAD ink and still produced no text is a line about to go
        # missing from the .srt, invisible everywhere else. See is_blank_frame.
        if is_blank_frame(cue):
            return 'flag_empty', 'blank frame'
        return 'flag_lost', 'BITMAP HAD TEXT — OCR read nothing'
    # ⭐ A mangled HI annotation — "[SCREAMS]" read as "Iscreams]". With the
    # opening bracket gone it no longer looks like an annotation to any filter,
    # so it survives into the .srt as nonsense. Measured at 1 in 184,098 cues
    # with ZERO false positives over the library; see unbalanced_brackets for
    # why parentheses are deliberately excluded.
    try:
        from .ocr_suspect import unbalanced_brackets
        if unbalanced_brackets(text):
            return 'flag_junk', 'unmatched [ ] — mangled HI?'
    except Exception:
        pass

    junk = {c for c in text if c in _OCR_JUNK_CHARS}
    if junk:
        return 'flag_junk', 'odd char ' + ''.join(sorted(junk))
    if len(_ALNUM_RE.sub('', text)) <= 1:
        return 'flag_short', 'almost no letters'

    # ── Word-level checks (modules/ocr_suspect.py) ──
    # ⚠️ Both of these NAME THE CORRECTION rather than just saying "suspect",
    # which is what makes them checkable at a glance against the bitmap sitting
    # beside the cue. Measured over 368,196 library cues:
    #     one-substitution   1 in 209 cues, ~all genuine (Iike -> like)
    #     function-word run  1 in 856 cues, 2 visible FPs in the top 25
    # ⛔ A third check — plain "word not in the dictionary" — was built,
    # measured at 1 in 54 cues with roughly 7% precision, and DROPPED. Its real
    # hits were already caught by the substitution check and the rest was the
    # show's own vocabulary (Aquaman, Hotchner, bollocks, nowt). Do not
    # reintroduce it; see docs/OCR_REVIEW_PANE.md for the numbers.
    try:
        hits = ocr_suspect_words(text, ocr_ignore)
        if hits:
            w, fix = hits[0]
            return 'flag_ocr', f'{w} -> {fix}?'
    except Exception:
        pass        # a flag is advisory; never let it break the review pane

    # Text far too short for how wide the bitmap was = a partial read.
    img_w = cue.get('img_w') or 0
    if img_w and check_width_ratio(text, img_w):
        return 'flag_short', f'{img_w}px bitmap, {len(text.strip())} chars'
    return None, ''


def _real_cue_count(cues):
    """How many cues actually carry text.

    ⚠️ OCR runs with for_review=True, so the cue list deliberately includes
    empty-OCR frames (marked 'empty') so the review pane can flag them — a
    bitmap with ink that OCR'd to nothing is the failure that is otherwise
    invisible. Those must never be counted as extracted cues, or every status
    message overstates the result.
    """
    if not cues:
        return 0
    return sum(1 for c in cues if (c.get('text') or '').strip())


def open_standalone_subtitle_editor(app, auto_video=None, auto_stream=None, auto_external=None):
        import tempfile

        def _known_caps():
            """The words Tony has confirmed the casing of, for the caps scan.

            ⚠️ READ FRESH ON EVERY CALL, never cached. He adds an acronym from
            the OCR pane's right-click menu and expects the highlight to go on
            the next redraw — a list snapshotted when the editor opened would
            keep flagging LAPD until he closed and reopened the window, which
            reads as the feature not working.

            ⚠️ Same list the Fix ALL CAPS filter uses to protect a word from
            being lowercased (batch_filter.py). That is deliberate: if LAPD is
            correct in caps, it is correct in BOTH places, and one list cannot
            disagree with itself. See add_user_word().
            """
            return (list(getattr(app, 'custom_cap_words', ()) or ())
                    + list(ignored_caps))

        editor = tk.Toplevel(app.root)
        editor.withdraw()
        editor.title("Docflix Subtitle Editor")
        geom_str = scaled_geometry(editor, 950, 650)
        editor.geometry(geom_str)
        editor.minsize(*scaled_minsize(editor, 700, 500))
        editor.resizable(True, True)
        # View → "Ask Before OCR". Read here so the prompt and the menu tick
        # agree from the first frame.
        ask_ocr_var = tk.BooleanVar(value=not (
            load_module_prefs('subtitle_editor') or {}).get(OCR_NO_CONFIRM, False))
        editor.update_idletasks()
        try:
            import re as _re
            gm = _re.match(r'(\d+)x(\d+)', geom_str)
            dw = int(gm.group(1)) if gm else editor.winfo_reqwidth()
            dh = int(gm.group(2)) if gm else editor.winfo_reqheight()
            pw = app.root.winfo_width()
            ph = app.root.winfo_height()
            px = app.root.winfo_x()
            py = app.root.winfo_y()
            x = px + (pw - dw) // 2
            y = py + (ph - dh) // 2
            editor.geometry(f'{dw}x{dh}+{max(0, x)}+{max(0, y)}')
        except Exception:
            pass
        editor.deiconify()

        # ── Shared mutable state ──
        cues = []
        original_cues = []
        undo_stack = []
        redo_stack = []
        current_path = [None]  # mutable ref for current file path
        video_source = [None]  # set when editing a subtitle from a video file
        # When set: {'path': video_path, 'stream_index': N, 'temp_srt': path,
        #            'streams': [...], 'stream_info': {...}}
        # Last path delivered by a drag-and-drop, purely so the crash report at
        # the bottom of this function can name it. See _on_editor_destroy.
        _last_drop = [None]
        # Filled in once the editor window exists; see _trace below.
        _editor_log = [None]

        def _trace(msg, level='INFO'):
            """Diagnostic line that SURVIVES the window dying.

            ⚠️ DO NOT USE app.add_log FOR CRASH DIAGNOSTICS. It only inserts
            into the GUI log panel, and it does so deferred via
            root.after(0, ...) — so a message logged while the editor is being
            torn down is queued into a widget that is about to stop existing,
            and is never written anywhere. The first version of this
            instrumentation did exactly that: a trap that could not spring,
            which is the same failure it was built to catch.
            stderr is captured into logs/video_converter_*.log by
            run_converter.sh, and flushing makes it survive an abort.

            ⭐ Tony, 2026-09-14: "should there be output into the main Encoder
            log?" No. It went there because _trace also called app.add_log,
            which writes to the MAIN window's panel — so the subtitle editor
            narrated itself into the encoder's window.

            ⚠️⚠️ AND IT WAS NOT AN EDGE CASE. Tony: "The OCR window doesn't open
            until a media file is dropped into the subtitle editor and it's
            scanned." So at drop time there is no panel yet, by construction —
            every single drop was guaranteed to land in the encoder log. A
            "fallback" that fires on the main path is not a fallback.

            So there are exactly two destinations now, and no third:
              - stderr, always, which is the durable record and the whole
                reason this function exists;
              - the OCR monitor's own Log panel, when that window is open.
            A line with nowhere visible to go is not lost — it is in the log
            file, which is where you look when diagnosing. That is better than
            noise in a window belonging to another tool.

            *level* is retained for call-site compatibility and is now unused.
            """
            try:
                sys.stderr.write(f"[Docflix/SubEditor] {msg}\n")
                sys.stderr.flush()
            except Exception:
                pass
            # ⭐ Tony, 2026-09-14: "Output from the OCR window is ... being
            # written to the encoder log as well." app.add_log writes to the
            # MAIN window's log panel, so every drop and close of the subtitle
            # editor was narrated into the encoder's log — a different tool's
            # window. This editor has its own Log panel; use it when it exists.
            #
            # ⚠️ A HOLDER, not a direct call. _trace runs from the drop handler
            # long before the editor window is built, and `_log` is defined in a
            # deeper scope that does not exist yet at that point. The list is
            # mutated (never rebound) so the inner scope can fill it in without
            # a `nonlocal`. Same pattern as _last_drop above.
            sink = _editor_log[0]
            if sink is not None:
                try:
                    sink(f"Subtitle Editor: {msg}")
                except Exception:
                    pass          # panel already gone — stderr above has it

        # ── Color tag names ──
        TAG_MODIFIED = 'modified'
        TAG_HI = 'has_hi'
        TAG_TAGS = 'has_tags'
        TAG_LONG = 'long_line'
        TAG_SEARCH = 'search_match'
        TAG_SPELL = 'has_spelling'
        TAG_CAPS = 'has_allcaps'
        TAG_MIDCAP = 'has_midcap'      # a capital INSIDE a word — lI, sO, hO
        TAG_COLON = 'has_colon'        # speaker label, or a : worth re-reading

        # ── Spell check state ──
        spell_error_indices = set()
        # {cue index: [misspelled word, ...]} — populated by _highlight_spelling,
        # which already receives this from run_spell_highlight_scan and used to
        # discard it. Feeds the Note column so it can say `sp: beheves` instead
        # of a bare `sp`; naming the word is the whole reason the Note beats a
        # colour. ⚠️ The INTERACTIVE dialog fills spell_error_indices one cue at
        # a time without words, so this may be empty for rows that set are in —
        # _row_note falls back to a bare marker rather than assuming.
        spell_error_words = {}
        # {cue index: [(wrong, correct), ...]} — wrong-case NAMES, which are a
        # different animal from a misspelling: there is exactly one right answer
        # and it is already stored, so the Note can name the fix rather than a
        # guess. Tony asked for these to light up too on 2026-09-26.
        # ⚠️ A caps error is INVISIBLE to a spell checker — adding "Hirst" to
        # the name list is what makes "hirst" correctly spelled. See the note
        # above name_case_lut in spell_checker.py.
        spell_name_fixes = {}
        # Has a spelling scan been run for the current file? Drives the status-bar
        # count that replaced the old results popup, and distinguishes "scanned,
        # found nothing" from "never scanned" — without it, a clean file and an
        # unscanned file look identical.
        # ⭐ Seeded from the SAVED preference (Tony, 2026-10-01: *"when I load
        # a new subtitle, I don't have to select those two every time"*).
        spell_scanned = [bool(getattr(app, 'sub_spell_highlight', False))]

        # ── Per-file character names ─────────────────────────────────────────
        # Tony, 2026-08-07: *"a 'add temp name' that would be cleared once the
        # file is saved. So the user gets a sub that has the name grace in it as
        # the main character, the user could add that name to the temp list and
        # not have to fix every instance of it."*
        #
        # ⚠️ THIS EXISTS BECAUSE SOME NAMES ARE ALSO COMMON WORDS, and no single
        # permanent list can be right about them. Measured on FIX ALL CAPS:
        #     without "Mark":  "I TOLD MARK"      -> "I told mark"        wrong
        #     with    "Mark":  "LEAVE YOUR MARK"  -> "Leave your Mark"    wrong
        # There is no setting that gets both. Grace, Bill, Art, Rose, Will,
        # Frank, Hope, Faith — adding any of them permanently trades one error
        # for another, and the common noun usually outnumbers the character.
        #
        # The ambiguity is scoped to the FILE — Grace is a character in this
        # episode and a noun in the next — so the list is scoped to the file too.
        #
        # ⚠️ CLEARED ON LOAD, NOT ON SAVE. Tony's first instinct was save, but
        # saving mid-session and carrying on is normal; wiping the list there
        # means the next Fix ALL CAPS silently lowercases the character again.
        # Load is the boundary that actually matches "different file, different
        # meaning", and it is where every other per-file flag already resets.
        temp_cap_words = []

        # ── Ignored in this file ─────────────────────────────────────────────
        # Tony, 2026-10-30: ignore a word without teaching the dictionary.
        # Scoped like temp_cap_words: cleared on load, not on save. Same rule as
        # the OCR pane's "Ignore in this episode".
        # ⚠️ Not added to temp_cap_words or extra_known. Those mean "this is a
        # NAME": Fix ALL CAPS would capitalise the word, and name_case_lut would
        # start flagging its lowercase form.
        # ⚠️ Spell is lowercase and case-insensitive; caps is case-sensitive,
        # for the reason given at scan_allcaps_words.
        ignored_spell = set()
        ignored_caps = set()

        def _drop_ignored_spell():
            """Remove ignored words from the live scan results, in place."""
            if not ignored_spell:
                return
            for i in list(spell_error_words):
                keep = [w for w in spell_error_words[i]
                        if w.lower() not in ignored_spell]
                if keep:
                    spell_error_words[i] = keep
                else:
                    del spell_error_words[i]
                    # ⚠️ A wrong-case name on the same cue is still a real flag.
                    if not spell_name_fixes.get(i):
                        spell_error_indices.discard(i)

        def _rebuild_stats():
            """Repaint the status bar. ONE definition, called from every path.

            ⚠️ There used to be two hand-copied versions of this — one in
            refresh_tree() and one in save_edit() — and they drifted. The caps
            count added 2026-08-06 went into refresh_tree only, so editing any
            cue inline silently wiped "N ALL CAPS" from the status bar. The
            highlighting stayed on; only the number vanished, which reads as
            "the mode turned itself off". Today's spell count would have
            inherited exactly the same bug. Duplicated display logic diverges;
            it is only a question of when.
            """
            deleted_count.set(len(original_cues) - len(cues))
            mod = sum(1 for i, c in enumerate(cues)
                      if i < len(original_cues)
                      and c['text'] != original_cues[i]['text'])
            modified_count.set(mod)
            long_count = sum(1 for c in cues
                             if any(len(l) > MAX_CHARS_PER_LINE
                                    for l in c['text'].split('\n')))
            parts = [
                f"{len(cues)} entries",
                f"{modified_count.get()} modified",
                f"{deleted_count.get()} removed",
            ]
            if long_count:
                parts.append(f"{long_count} long lines")
            if caps_highlight_on[0]:
                parts.append(f"{len(scan_allcaps_words(cues, _known_caps())[0])} ALL CAPS")
            # Shown only once a scan has run, so "0 misspelled" means
            # checked-and-clean rather than never-checked.
            if spell_scanned[0]:
                parts.append(f"{len(spell_error_indices)} misspelled")
            stats_label.configure(text=" │ ".join(parts))

        # ALL CAPS highlighting is a MODE, not a one-shot paint job.
        # Storing a set of matching row indices would go stale the instant a cue
        # is deleted — every index after it shifts by one. So keep only a flag and
        # let refresh_tree() re-scan; the scan is a regex pass over the cue list
        # and costs nothing next to rebuilding the Treeview itself.
        caps_highlight_on = [bool(getattr(app, 'sub_caps_highlight', False))]

        # ── Undo / Redo ──
        def push_undo():
            undo_stack.append([dict(c) for c in cues])
            redo_stack.clear()

        def do_undo(event=None):
            nonlocal cues
            if not undo_stack:
                return
            redo_stack.append([dict(c) for c in cues])
            cues = undo_stack.pop()
            refresh_tree(cues)

        def do_redo(event=None):
            nonlocal cues
            if not redo_stack:
                return
            undo_stack.append([dict(c) for c in cues])
            cues = redo_stack.pop()
            refresh_tree(cues)

        editor.bind('<Control-z>', do_undo)
        editor.bind('<Control-y>', do_redo)
        editor.bind('<Control-Z>', do_undo)
        editor.bind('<Control-Y>', do_redo)

        # ── Track state ──
        modified_count = tk.IntVar(value=0)
        deleted_count = tk.IntVar(value=0)

        # ── Classification for color coding ──
        _orig_texts = set()

        def _classify_cue(cue, orig_text=None):
            tags = set()
            text = cue['text']
            if orig_text is not None and text != orig_text:
                tags.add(TAG_MODIFIED)
            if re.search(r'\[.*?\]|\(.*?\)|♪|♫', text):
                tags.add(TAG_HI)
            if re.search(r'<[^>]+>|\{\\[^}]+\}', text):
                tags.add(TAG_TAGS)
            for line in text.split('\n'):
                if len(line) > MAX_CHARS_PER_LINE:
                    tags.add(TAG_LONG)
                    break
            return tags

        # ══════════════════════════════════════════════════════════════════════
        # Menu bar
        # ══════════════════════════════════════════════════════════════════════
        menubar = tk.Menu(editor)
        editor.configure(menu=menubar)

        # ── File menu ──
        file_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="File", menu=file_menu)

        def load_file(sub_path):
            """Load a subtitle file into the editor by path."""
            sub_exts = {'.srt', '.ass', '.ssa', '.vtt', '.sub', '.idx'}
            ext = Path(sub_path).suffix.lower()
            if ext in ('.idx', '.sub'):
                # .sub can be text (MicroDVD) or bitmap (VobSub).
                # .idx is always VobSub. Probe to detect bitmap codec.
                is_vobsub = (ext == '.idx')
                if ext == '.sub':
                    try:
                        probe = subprocess.run(
                            ['ffprobe', '-v', 'quiet', '-print_format', 'json',
                             '-show_streams', sub_path],
                            capture_output=True, text=True, timeout=15)
                        import json as _json
                        streams = _json.loads(probe.stdout).get('streams', [])
                        is_vobsub = any(s.get('codec_name') == 'dvd_subtitle'
                                        for s in streams)
                    except Exception:
                        pass
                if is_vobsub:
                    # Find the IDX file (needed for timing; ffmpeg reads
                    # the pair from whichever one you point it at)
                    stem = sub_path[:-4]
                    idx_path = stem + '.idx'
                    if not os.path.exists(idx_path):
                        idx_path = stem + '.IDX'
                    sub_pair = stem + '.sub'
                    if not os.path.exists(sub_pair):
                        sub_pair = stem + '.SUB'
                    if not os.path.exists(idx_path) or not os.path.exists(sub_pair):
                        missing = '.idx' if not os.path.exists(idx_path) else '.sub'
                        messagebox.showerror("Missing File",
                            f"Cannot find matching {missing} file for:\n"
                            f"{os.path.basename(sub_path)}\n\n"
                            f"IDX/SUB files must be in the same folder "
                            f"with the same name.",
                            parent=editor)
                        return
                    load_video_subtitle(idx_path)
                    return
                # Not VobSub — fall through to text subtitle handling
            if ext not in sub_exts:
                messagebox.showwarning("Unsupported Format",
                    f"Not a recognised subtitle file:\n{os.path.basename(sub_path)}",
                    parent=editor)
                return
            if ext in ('.srt',):
                try:
                    # ⚠️⚠️ utf-8-sig, NOT utf-8. A UTF-8 BOM glues itself to the
                    # first cue's index — the line becomes "\ufeff1" instead of
                    # "1" — so block 1 fails to parse and the editor silently
                    # opens at cue 2. Tony, 2026-09-28: "when I load it into
                    # Docflix Subtitle Editor, that first line is missing
                    # completely." Measured on his Stargate SG-1 S02E01:
                    #       utf-8      -> 664 cues, starts at "It's over, Jack."
                    #       utf-8-sig  -> 665 cues, starts at "Previously on..."
                    # ⭐ VLC and Gnome Subtitles both strip it, which is why the
                    # file looks fine everywhere else and the editor looks broken.
                    # ⛔ The .vtt branch nine lines below ALREADY used utf-8-sig
                    # and even carried the comment "utf-8-sig drops the BOM" —
                    # the lesson was learned once and never carried across. Two
                    # read paths, one fixed. utf-8-sig is safe on BOM-less files.
                    with open(sub_path, 'r', encoding='utf-8-sig', errors='replace') as f:
                        srt_text = f.read()
                except Exception as e:
                    messagebox.showerror("Error", f"Failed to read file:\n{e}",
                                         parent=editor)
                    return
            elif ext == '.vtt':
                # Native WebVTT parse. ffmpeg's webvtt demuxer silently emits an EMPTY
                # SRT for HLS/broadcast .vtt carrying an `X-TIMESTAMP-MAP` header (common
                # in captured captions) — so parse it ourselves. utf-8-sig drops the BOM.
                try:
                    with open(sub_path, 'r', encoding='utf-8-sig', errors='replace') as f:
                        srt_text = _vtt_to_srt(f.read())
                except Exception as e:
                    messagebox.showerror("Error", f"Failed to read .vtt:\n{e}",
                                         parent=editor)
                    return
            else:
                # Convert to SRT via ffmpeg
                tmp_srt = tempfile.NamedTemporaryFile(suffix='.srt', delete=False,
                                                       mode='w', encoding='utf-8')
                tmp_srt.close()
                cmd = ['ffmpeg', '-y', '-i', sub_path, '-c:s', 'srt', tmp_srt.name]
                try:
                    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                    if result.returncode != 0:
                        messagebox.showerror("Error",
                            f"Failed to convert subtitle:\n{result.stderr[-300:]}",
                            parent=editor)
                        os.unlink(tmp_srt.name)
                        return
                except Exception as e:
                    messagebox.showerror("Error", f"Convert error:\n{e}", parent=editor)
                    os.unlink(tmp_srt.name)
                    return
                with open(tmp_srt.name, 'r', encoding='utf-8', errors='replace') as f:
                    srt_text = f.read()
                os.unlink(tmp_srt.name)

            title = f"Docflix Subtitle Editor — {os.path.basename(sub_path)}"
            if _load_cues_into_editor(srt_text, title, sub_path):
                app.add_log(f"Opened subtitle file: {os.path.basename(sub_path)} "
                             f"({len(cues)} entries)", 'INFO')

        def _load_cues_into_editor(srt_text, title, source_path):
            """Common logic: parse SRT text and load cues into the editor."""
            nonlocal cues, original_cues
            new_cues = parse_srt(srt_text)
            if not new_cues:
                messagebox.showwarning("Empty",
                    f"No subtitle cues found in:\n{os.path.basename(source_path)}",
                    parent=editor)
                return False

            cues = new_cues
            original_cues = [dict(c) for c in cues]
            _orig_texts.clear()
            _orig_texts.update(c['text'] for c in original_cues)
            undo_stack.clear()
            redo_stack.clear()
            # Highlight state belongs to the file that was open, not to the
            # window. Without this you load a fresh subtitle and it arrives
            # pre-highlighted from the last one — the marks would be real (the
            # scan re-runs) but you never asked for them, and for spelling they'd
            # be plain wrong: stale row indices pointing into a different file.
            # (Tony, 2026-08-06.)
            # ⚠️ MODE vs RESULTS. The mode is Tony's standing preference and
            # SURVIVES the load; the results below do NOT, because stale row
            # indices point into the file just closed (his note, 2026-08-06 —
            # that half of the original reasoning is still exactly right).
            # refresh_tree() re-runs both scans against the NEW cues, so the
            # highlights that appear are freshly earned, not inherited.
            caps_highlight_on[0] = bool(getattr(app, 'sub_caps_highlight', False))
            spell_error_indices.clear()
            # ⚠️ The two detail maps go with the index set. They were NOT being
            # cleared here before — a leftover {index: words} from the previous
            # file would have fed the Note column the old file's words for as
            # long as the new file went unscanned.
            spell_error_words.clear()
            spell_name_fixes.clear()
            # Clear the SCANNED flag too, not just the results. Leaving it set
            # would show "0 misspelled" on a brand-new file that was never
            # checked — a clean bill of health nobody asked for and nobody
            # earned. Same class of lie as a stale highlight.
            spell_scanned[0] = bool(getattr(app, 'sub_spell_highlight', False))
            # Per-file character names die with the file they belonged to.
            # "Grace" is a character here and a noun in the next episode.
            temp_cap_words.clear()
            ignored_spell.clear()
            ignored_caps.clear()
            current_path[0] = source_path
            editor.title(title)
            # If a waveform is already up, it belongs to the PREVIOUS file's
            # video. Follow the new subtitle to its own. Deferred via after()
            # because this runs while the window is still being built on first
            # open, and the timeline does not exist yet at that point.
            editor.after(0, _follow_waveform_to_subtitle)

            placeholder.pack_forget()
            content_frame.pack(fill='both', expand=True)
            _set_menus_state('normal')
            refresh_tree(cues)
            # Scroll to top for newly loaded file
            tree.yview_moveto(0)
            return True

        def load_video_subtitle(video_path):
            """Probe a video file for subtitle streams, let the user pick one,
            extract it, and load it into the editor for editing."""
            nonlocal cues, original_cues

            # Bitmap codecs that can't be converted to SRT
            BITMAP_CODECS = {'hdmv_pgs_subtitle', 'dvd_subtitle', 'dvb_subtitle',
                             'dvb_teletext', 'xsub'}

            # ── Scanning dialog — runs probes in background thread ──
            scan_dlg = tk.Toplevel(editor)
            scan_dlg.title("Scanning")
            scan_dlg.resizable(False, False)
            scan_dlg.transient(editor)
            scan_dlg.overrideredirect(False)

            scan_f = ttk.Frame(scan_dlg, padding=20)
            scan_f.pack(fill='both', expand=True)
            ttk.Label(scan_f,
                      text=f"Scanning for subtitles in\n"
                           f"{os.path.basename(video_path)}...",
                      wraplength=350).pack(pady=(0, 10))
            scan_bar = ttk.Progressbar(scan_f, mode='indeterminate', length=300)
            scan_bar.pack(pady=(0, 5))
            scan_bar.start(15)
            app._center_on_main(scan_dlg)
            scan_dlg.grab_set()
            scan_dlg.protocol('WM_DELETE_WINDOW', lambda: None)

            # ⚠️⚠️ THE SCAN DIALOG USED TO WAIT ON CC DETECTION, AND THAT IS
            # ~100% OF THE WAIT. Tony, 2026-09-18: "When I drop a file into the
            # Subtitle Editor and it's running its scan, it takes a real long
            # time to present the list." Measured on a 9.1 GB remux:
            #
            #     get_subtitle_streams           0.03 s   <- the list he wants
            #     detect_cc_types               16.34 s
            #       of which ccextractor direct 10.48 s — and it FAILS (rc=10)
            #       before falling through to the TS-pipe tier anyway
            #
            # The list is ready in 30 milliseconds and then sits behind a probe
            # whose answer is not needed to draw it.
            #
            # ⚠️ IT CANNOT SIMPLY BE DEFERRED. Downstream, `all_options` is
            # text + bitmap + CC entries and `len(all_options) == 1` auto-opens
            # WITHOUT a picker. Publish the list with CC unknown and a file with
            # one text track plus one CC would silently auto-open the text track
            # instead of asking.
            # ⭐ So it is deferred ONLY when >= 2 real streams already exist: a
            # picker is then guaranteed and no downstream decision can turn on
            # the CC answer. CC rows are appended to that picker when they land.
            # ⛔ Do NOT "optimise" further by skipping CC detection when text
            # subtitles exist — that is the detector/doer divergence trap. The
            # check would stop knowing what the extractor knows, and a file with
            # both real subs and CCs would quietly lose the CC option.
            scan_result = [None]      # (streams, cc_types) — the complete answer
            streams_holder = [None]   # published as soon as ffprobe returns
            cc_holder = [None]        # published when detection finishes
            dismissed = [False]

            def _do_scan():
                streams_holder[0] = get_subtitle_streams(video_path)
                cc = detect_cc_types(video_path)
                cc_holder[0] = cc
                scan_result[0] = (streams_holder[0], cc)

            scan_thread = threading.Thread(target=_do_scan, daemon=True)
            scan_thread.start()

            def _dismiss_scan_dialog():
                if dismissed[0]:
                    return
                dismissed[0] = True
                scan_bar.stop()
                try:
                    scan_dlg.grab_release()
                    scan_dlg.destroy()
                except tk.TclError:
                    pass

            def _check_scan():
                # ⭐ Fast path: list known, and a picker is guaranteed.
                if (streams_holder[0] is not None and cc_holder[0] is None
                        and len(streams_holder[0]) >= 2):
                    _dismiss_scan_dialog()
                    _finish_load_video(video_path, streams_holder[0], None,
                                       cc_pending=cc_holder)
                    return
                if scan_thread.is_alive():
                    editor.after(50, _check_scan)
                    return
                _dismiss_scan_dialog()
                _finish_load_video(video_path, *scan_result[0])

            editor.after(50, _check_scan)

        def _convert_unreadable_subs(video_path, on_done):
            """Convert WebVTT tracks to SRT, with a real progress dialog.

            ⚠️ The completion callback is PASSED IN, not looked up. The first
            version called a helper defined one scope deeper (inside
            load_video_subtitle) — it compiled, and test_no_undefined_names did
            not flag it because the name IS bound in the file, just nowhere
            reachable from here. It would have been a NameError the first time
            anyone converted from the editor.

            ⚠️ Same underlying fix() the main window uses — imported, not
            copied. Two implementations of a media-rewriting operation would
            drift, and only one of them would have the verification.
            """
            dlg = tk.Toplevel(editor)
            dlg.title("Converting subtitles")
            dlg.resizable(False, False)
            dlg.transient(editor)
            fr = ttk.Frame(dlg, padding=20)
            fr.pack(fill='both', expand=True)
            lbl = ttk.Label(fr, text="Preparing\u2026", wraplength=380)
            lbl.pack(pady=(0, 10))
            bar = ttk.Progressbar(fr, mode='determinate', length=340, maximum=100)
            bar.pack(pady=(0, 5))
            note = ttk.Label(fr, text=os.path.basename(video_path),
                             wraplength=380, foreground='#888')
            note.pack()
            app._center_on_main(dlg)
            dlg.grab_set()
            dlg.protocol('WM_DELETE_WINDOW', lambda: None)

            state = {'done': False, 'ok': False}

            def _prog(msg, frac):
                def _ui():
                    try:
                        bar['value'] = max(0.0, min(1.0, frac)) * 100.0
                        lbl.configure(text=msg)
                    except Exception:
                        pass
                editor.after(0, _ui)

            def _work():
                try:
                    # ⚠️ Defensive: the app normally runs as
                    # `python3 .../video_converter.py`, which puts the project
                    # root on sys.path[0] automatically. Do not rely on that —
                    # a failed import here surfaces to the user as a confusing
                    # "conversion failed" rather than as a missing file.
                    import sys as _sys, os as _os
                    _root = _os.path.dirname(_os.path.dirname(
                        _os.path.abspath(__file__)))
                    if _root not in _sys.path:
                        _sys.path.insert(0, _root)
                    from fix_webvtt_subs import fix as _fix
                    state['ok'] = _fix(video_path, replace=True, verbose=False,
                                       progress=_prog)
                except Exception as exc:
                    state['err'] = str(exc)
                    state['ok'] = False
                state['done'] = True

            threading.Thread(target=_work, daemon=True).start()

            def _wait():
                if not state['done']:
                    editor.after(80, _wait)
                    return
                try:
                    dlg.grab_release(); dlg.destroy()
                except Exception:
                    pass
                if not state['ok']:
                    messagebox.showerror(
                        "Conversion failed",
                        "The subtitles could not be converted.\n\n%s\n\n"
                        "The file was left unchanged."
                        % state.get('err', 'Verification did not pass.'),
                        parent=editor)
                on_done(state['ok'])

            editor.after(80, _wait)

        def _finish_load_video(video_path, streams, cc_types, _converted=False,
                               cc_pending=None):
            """Continue loading after subtitle/CC scanning completes.

            ⚠️ `cc_types` may be None when `cc_pending` is supplied — that is the
            fast path where the stream list is shown before CC detection has
            finished. See the long note at the call site. It is only ever used
            with >= 2 real streams, which guarantees a picker and keeps every
            decision below independent of the CC answer.
            """
            nonlocal cues, original_cues
            cc_types = cc_types or {}

            # ⚠️ Subtitle tracks ffmpeg cannot decode (WebVTT in Matroska) come
            # back as codec_name "unknown". They are NOT bitmap, so they fall
            # through into text_streams below and are offered to the user as
            # normal — and then extract to an EMPTY file. The editor would open
            # with no cues and no explanation.
            #
            # Same offer as the main window, so a user who lives in the editor
            # is not sent to a command line. See fix_webvtt_subs.py.
            if not _converted:
                unreadable = [s for s in streams
                              if (s.get('codec_name') or '').lower() == 'unknown']
                if unreadable:
                    if messagebox.askyesno(
                            "Subtitles ffmpeg cannot read",
                            "This file stores its subtitles in a format ffmpeg "
                            "cannot read (WebVTT inside Matroska), so they "
                            "cannot be loaded for editing.\n\n"
                            "Convert them to SRT now? The video and audio are "
                            "NOT re-encoded, and nothing is changed unless "
                            "every check passes.",
                            parent=editor):
                        def _resume(_ok):
                            # ⚠️ Re-scan rather than reusing the old list: after
                            # a successful convert the codec is subrip instead
                            # of "unknown", and indices may have moved.
                            _finish_load_video(video_path,
                                               get_subtitle_streams(video_path),
                                               detect_cc_types(video_path),
                                               _converted=True)
                        _convert_unreadable_subs(video_path, _resume)
                        return          # _resume continues the load
                    # Declined: drop them so they are not offered as options
                    # that would silently load nothing.
                    streams = [s for s in streams if s not in unreadable]

            BITMAP_CODECS = {'hdmv_pgs_subtitle', 'dvd_subtitle', 'dvb_subtitle',
                             'dvb_teletext', 'xsub'}

            # Separate text and bitmap subtitle streams
            text_streams = [s for s in streams
                            if s['codec_name'] not in BITMAP_CODECS]
            bitmap_streams = [s for s in streams
                              if s['codec_name'] in BITMAP_CODECS]

            # Build virtual CC entries for each detected type
            cc_entries = []
            if cc_types.get('eia_608'):
                cc_entries.append({
                    'index': -1,        # sentinel — not a real stream
                    'codec_name': 'eia_608',
                    'language': 'eng',
                    'title': 'Closed Captions (EIA-608)',
                    'default': False,
                    'forced': False,
                    'sdh': False,
                    '_is_cc': True,
                    '_cc_type': 'eia_608',
                })
            if cc_types.get('eia_708'):
                cc_entries.append({
                    'index': -2,        # sentinel — not a real stream
                    'codec_name': 'eia_708',
                    'language': 'eng',
                    'title': 'Closed Captions (CEA-708)',
                    'default': False,
                    'forced': False,
                    'sdh': False,
                    '_is_cc': True,
                    '_cc_type': 'eia_708',
                })

            if not text_streams and not bitmap_streams and not cc_entries:
                messagebox.showinfo("No Subtitles",
                    f"No subtitle streams found in:\n"
                    f"{os.path.basename(video_path)}",
                    parent=editor)
                return

            # If exactly one option total, use it directly
            # Mark bitmap streams so we know to use OCR
            for s in bitmap_streams:
                s['_is_bitmap'] = True
            all_options = text_streams + bitmap_streams + cc_entries
            if len(all_options) == 1:
                chosen = all_options[0]
            else:
                # Build combined list for picker: text streams + CC entries
                picker_streams = all_options
                chosen = [None]  # mutable ref for dialog result

                picker = tk.Toplevel(editor)
                picker.title("Select Subtitle Stream")
                picker.geometry(scaled_geometry(picker, 640, 420))
                picker.minsize(*scaled_minsize(picker, 500, 300))
                picker.transient(editor)
                picker.grab_set()
                app._center_on_main(picker)
                picker.resizable(True, True)

                ttk.Label(picker,
                          text=f"Select a subtitle stream to edit from:\n"
                               f"{os.path.basename(video_path)}",
                          padding=(10, 10)).pack()

                # ── Treeview with columns ──
                tree_frame = ttk.Frame(picker)
                tree_frame.pack(fill='both', expand=True, padx=10, pady=5)

                scrollbar = ttk.Scrollbar(tree_frame, orient='vertical')
                scrollbar.pack(side='right', fill='y')

                cols = ('stream', 'lang', 'format', 'title', 'flags')
                stream_tree = ttk.Treeview(tree_frame, columns=cols,
                                           show='headings', height=8,
                                           selectmode='browse',
                                           yscrollcommand=scrollbar.set)
                scrollbar.config(command=stream_tree.yview)

                stream_tree.heading('stream', text='#')
                stream_tree.heading('lang', text='Language')
                stream_tree.heading('format', text='Format')
                stream_tree.heading('title', text='Title')
                stream_tree.heading('flags', text='Flags')

                stream_tree.column('stream', width=50, minwidth=40, stretch=False)
                stream_tree.column('lang', width=90, minwidth=70, stretch=False)
                stream_tree.column('format', width=70, minwidth=60, stretch=False)
                stream_tree.column('title', width=200, minwidth=100, stretch=True)
                stream_tree.column('flags', width=140, minwidth=100, stretch=False)

                stream_tree.pack(fill='both', expand=True)

                for i, s in enumerate(picker_streams):
                    is_cc = s.get('_is_cc', False)
                    is_bitmap = s.get('_is_bitmap', False)
                    lang = s['language'] if s['language'] != 'und' else 'Unknown'
                    flags = []
                    if s['default']:
                        flags.append('Default')
                    if s['sdh']:
                        flags.append('SDH')
                    if s['forced']:
                        flags.append('Forced')
                    if is_cc:
                        flags.append('CC')
                    if is_bitmap:
                        flags.append('OCR')
                    flag_str = ', '.join(flags) if flags else ''
                    title_str = s['title'] if s['title'] else ''
                    stream_id = 'CC' if is_cc else str(s['index'])
                    stream_tree.insert('', 'end', iid=str(i),
                                       values=(stream_id, lang,
                                               s['codec_name'], title_str,
                                               flag_str))

                stream_tree.selection_set('0')

                # ⭐ CC detection is still running — show that honestly and fold
                # the real rows in when they land. A placeholder row rather than
                # silence, so a user who wants closed captions knows to wait
                # rather than concluding the file has none.
                # ⚠️ The placeholder is NOT selectable as a stream: `on_select`
                # indexes `picker_streams`, and the placeholder has no entry
                # there, so it is guarded below.
                if cc_pending is not None:
                    ph_iid = 'cc_pending'
                    stream_tree.insert('', 'end', iid=ph_iid,
                                       values=('…', '', '', 'Checking for '
                                               'closed captions…', ''))

                    def _poll_cc():
                        if not stream_tree.winfo_exists():
                            return
                        cc = cc_pending[0]
                        if cc is None:
                            picker.after(150, _poll_cc)
                            return
                        try:
                            stream_tree.delete(ph_iid)
                        except tk.TclError:
                            return
                        for _t, _label in (('eia_608', 'Closed Captions (EIA-608)'),
                                           ('eia_708', 'Closed Captions (CEA-708)')):
                            if not cc.get(_t):
                                continue
                            entry = {
                                'index': -1 if _t == 'eia_608' else -2,
                                'codec_name': _t, 'language': 'eng',
                                'title': _label, 'default': False,
                                'forced': False, 'sdh': False,
                                '_is_cc': True, '_cc_type': _t,
                            }
                            picker_streams.append(entry)
                            stream_tree.insert(
                                '', 'end', iid=str(len(picker_streams) - 1),
                                values=('CC', 'eng', _t, _label, 'CC'))

                    picker.after(150, _poll_cc)

                def on_select():
                    sel = stream_tree.selection()
                    # ⚠️ The "Checking for closed captions…" placeholder has a
                    # non-numeric iid and no entry in picker_streams. Selecting
                    # it and hitting OK would raise ValueError on a Tk callback
                    # — which surfaces as a dead button, not a traceback.
                    if sel and sel[0].isdigit():
                        chosen[0] = picker_streams[int(sel[0])]
                    elif sel:
                        return          # placeholder — ignore, keep the picker open
                    picker.destroy()

                def on_double_click(event):
                    on_select()

                stream_tree.bind('<Double-1>', on_double_click)

                btn_frame = ttk.Frame(picker, padding=(10, 8, 10, 10))
                btn_frame.pack(fill='x')
                ttk.Button(btn_frame, text="Edit Selected",
                           command=on_select).pack(side='right', padx=(4, 0))
                ttk.Button(btn_frame, text="Cancel",
                           command=picker.destroy).pack(side='right')

                picker.wait_window()

                chosen = chosen[0]
                if chosen is None:
                    return  # user cancelled

            # Extract the selected stream to a temp SRT file
            is_cc = chosen.get('_is_cc', False)
            is_bitmap = chosen.get('_is_bitmap', False)
            stream_index = chosen['index']

            # ── Warn user about OCR for bitmap subtitles ──
            if is_bitmap:
                codec = chosen.get('codec_name', 'bitmap')
                lang = chosen.get('language', 'und')
                codec_label = {'hdmv_pgs_subtitle': 'PGS',
                               'dvd_subtitle': 'VobSub',
                               'dvb_subtitle': 'DVB'}.get(codec, codec)
                _se = load_module_prefs('subtitle_editor') or {}
                if not _se.get(OCR_NO_CONFIRM, False):
                    proceed, never = confirm_bitmap_ocr(
                        editor, codec_label, stream_index, lang)
                    if not proceed:
                        return
                    if never:
                        # ⚠️ save_module_prefs writes BOTH stores — one alone
                        # leaves the other stale (the 3.19.3 split).
                        _se[OCR_NO_CONFIRM] = True
                        try:
                            save_module_prefs('subtitle_editor', _se)
                        except Exception:
                            pass
                        ask_ocr_var.set(False)

            tmp_srt = tempfile.NamedTemporaryFile(suffix='.srt', delete=False,
                                                   mode='w', encoding='utf-8')
            tmp_srt.close()

            cc_type = chosen.get('_cc_type', 'eia_608') if is_cc else None

            if is_cc:
                type_label = 'EIA-608' if cc_type == 'eia_608' else 'CEA-708'
                extract_label = f"Extracting {type_label} closed captions"
            elif is_bitmap:
                extract_label = f"OCR bitmap subtitle stream #{stream_index}"
            else:
                extract_label = f"Importing subtitle stream #{stream_index}"

            # ── Bitmap OCR: launch live monitor window ──
            if is_bitmap:
                import time as _time
                try:
                    from PIL import Image, ImageTk
                    _has_pil = True
                except ImportError:
                    _has_pil = False

                ocr_lang = chosen.get('language', 'eng')
                if ocr_lang == 'und':
                    ocr_lang = 'eng'
                lang_display = chosen['language'] if chosen['language'] != 'und' else '?'

                cancel_event = threading.Event()
                ocr_result = [None]
                # Whole-LIST review scans, unlike flag_ocr_cue / cue_has_colon
                # which judge one cue in isolation. Spelling needs the rest of
                # the episode to tell a typo from a character name, and the
                # ALL-CAPS scan is cheapest done once. Recomputed by
                # _run_review_scans() whenever the cue list changes; _refresh_row
                # only ever reads them.
                # ⚠️ Mutable containers, not bare names — _refresh_row and
                # _rebuild_cue_tree are closures and rebinding a local in one
                # would leave the other pointing at the old object. Same reason
                # ocr_result is a list.
                review_spell = [set(), {}]     # (indices, {idx: [word, ...]})
                review_caps = [set(), {}]      # (indices, {idx: {WORD, ...}})
                # ⭐ WRONG-CASE NAMES: {idx: [(bad, good), ...]}.
                # ⚠️⚠️ These were COMPUTED AND THROWN AWAY until 2026-10-01.
                # run_spell_highlight_scan builds them whenever `name_fixes` is
                # a dict, and this pane called it with the default None — so a
                # cue whose ONLY fault was a miscased name produced no entry at
                # all and never went pink. Tony asked for exactly this on
                # 2026-09-26 (*"Yes I want names to be lit as well"*); it has
                # worked in the Subtitle Editor and been silently dead here.
                review_names = {}
                # Words dismissed for THIS review only, via the right-click
                # menu's "Ignore in this episode". Deliberately NOT persisted —
                # the two dictionary entries are permanent and this one is not,
                # which is the whole difference between them. A throwaway
                # judgement that quietly became permanent would be worse than
                # no ignore at all.
                review_ignore = set()
                # ⚠️ Separate from review_ignore and CASE-SENSITIVE, matching
                # how the caps scan compares. Sharing one set would mean
                # ignoring the word "shield" also silenced "SHIELD", which are
                # two different judgements about two different things.
                review_caps_ignore = set()
                # ⚠️ A THIRD ignore list, for the OCR suspect flags. It cannot
                # share review_ignore: that one is consulted by the SPELL scan,
                # and an OCR-suspect word is very often a perfectly-spelled word
                # ("Lorne") that the spell checker never objected to. Silencing
                # it in the spell list would therefore do nothing at all.
                # Case-insensitive, matching ocr_suspect_words().
                review_ocr_ignore = set()

                # ── Monitor window ──
                mon = tk.Toplevel(editor)
                mon.title(f"OCR — {os.path.basename(video_path)}")
                mon.minsize(*scaled_minsize(mon, 650, 550))
                # ⭐ Remember the window SIZE between files (Tony, 2026-10-23: "Each
                # file I load, I have to resize the window so I can see all of the
                # text"). Size only: position still centres on the main window.
                _saved = load_module_prefs('ocr_monitor')
                try:
                    _w = min(int(_saved['width']), mon.winfo_screenwidth() - 40)
                    _h = min(int(_saved['height']), mon.winfo_screenheight() - 80)
                    mon.geometry(f"{_w}x{_h}")
                except (KeyError, TypeError, ValueError):
                    mon.geometry(scaled_geometry(mon, 800, 750))
                mon.resizable(True, True)
                app._center_on_main(mon)

                # ⚠️ Saved on <Destroy>, not in _close_monitor: the window is also
                # destroyed after Load-into-Editor and other paths, and every
                # one of them should remember the size. The size is tracked from
                # <Configure> because by the time <Destroy> fires the geometry is
                # no longer reliable. A binding on a Toplevel also fires for every
                # child widget, hence the `e.widget is mon` checks.
                _mon_size = [None]

                def _track_mon_size(e):
                    if e.widget is mon and e.width > 1 and e.height > 1:
                        _mon_size[0] = (e.width, e.height)

                def _remember_mon_size(e):
                    if e.widget is mon and _mon_size[0]:
                        save_module_prefs('ocr_monitor', {'width': _mon_size[0][0],
                                                          'height': _mon_size[0][1]})

                mon.bind('<Configure>', _track_mon_size, add='+')
                mon.bind('<Destroy>', _remember_mon_size, add='+')

                main_f = ttk.Frame(mon, padding=10)
                main_f.pack(fill='both', expand=True)
                main_f.columnconfigure(0, weight=1)
                main_f.rowconfigure(2, weight=3)  # cue list gets more space
                main_f.rowconfigure(4, weight=1)  # log gets less space

                # ── Top: progress bar + stats ──
                top_f = ttk.Frame(main_f)
                top_f.grid(row=0, column=0, sticky='ew', pady=(0, 8))
                top_f.columnconfigure(1, weight=1)

                progress_var = tk.DoubleVar(value=0)
                status_label = ttk.Label(top_f, text="Initializing OCR...")
                status_label.grid(row=0, column=0, sticky='w', padx=(0, 8))
                progress_bar = ttk.Progressbar(top_f, variable=progress_var,
                                                maximum=100, mode='determinate')
                progress_bar.grid(row=0, column=1, sticky='ew')

                stats_label = ttk.Label(top_f, text="")
                stats_label.grid(row=1, column=0, columnspan=2, sticky='w', pady=(4, 0))

                # ── Middle: image preview + OCR text ──
                mid_f = ttk.LabelFrame(main_f, text="Current Frame", padding=6)
                mid_f.grid(row=1, column=0, sticky='ew', pady=(0, 8))
                mid_f.columnconfigure(1, weight=1)

                img_label = ttk.Label(mid_f, text="[waiting]", anchor='center',
                                      width=40, relief='sunken')
                img_label.grid(row=0, column=0, sticky='nsew', padx=(0, 8))
                img_label._photo = None

                text_frame = ttk.Frame(mid_f)
                text_frame.grid(row=0, column=1, sticky='nsew')
                text_frame.rowconfigure(0, weight=1)
                text_frame.columnconfigure(0, weight=1)

                ttk.Label(text_frame, text="OCR Text:",
                          font=('Helvetica', 9, 'bold')).grid(
                    row=0, column=0, sticky='nw')
                # ⚠️ An editable Text, not a Label. This is the whole point of
                # the review pane: read the bitmap, fix the text in place.
                # Multi-line because subtitle cues are — a single-line Entry
                # would silently eat the line break on two-line cues.
                ocr_text_var = tk.StringVar(value="")   # kept: live-run display
                # ⚠️ READ-ONLY throughout. Editing happens inline in the cue
                # list (double-click); this panel is the view of the selected
                # cue beside its bitmap. Two places to type the same text
                # would just be two places to lose it.
                ocr_text_box = tk.Text(text_frame, height=3, wrap='word',
                                       font=('Courier', 11),
                                       relief='sunken', borderwidth=1,
                                       state='disabled')
                ocr_text_box.grid(row=1, column=0, sticky='nsew')
                text_frame.rowconfigure(1, weight=1)

                def _set_ocr_text(s):
                    """Replace the box contents, honouring its read-only state.

                    ⚠️ A disabled tk.Text rejects programmatic writes too, so
                    the state has to be lifted and restored around the edit —
                    otherwise the live display silently stops updating.
                    """
                    try:
                        was = str(ocr_text_box.cget('state'))
                        ocr_text_box.configure(state='normal')
                        ocr_text_box.delete('1.0', 'end')
                        ocr_text_box.insert('1.0', s or '')
                        ocr_text_box.configure(state=was)
                    except tk.TclError:
                        pass

                def _get_ocr_text():
                    try:
                        return ocr_text_box.get('1.0', 'end-1c')
                    except tk.TclError:
                        return ''
                time_label = ttk.Label(text_frame, text="", foreground='gray')
                time_label.grid(row=2, column=0, sticky='sw', pady=(4, 0))

                # ── Bottom: scrolling cue list ──
                cue_frame = ttk.LabelFrame(main_f, text="Extracted Cues", padding=5)
                cue_frame.grid(row=2, column=0, sticky='nsew')
                cue_frame.columnconfigure(0, weight=1)
                cue_frame.rowconfigure(0, weight=1)

                cue_columns = ('idx', 'time', 'text', 'note')
                cue_tree = ttk.Treeview(cue_frame, columns=cue_columns,
                                        show='headings', height=8)
                cue_tree.grid(row=0, column=0, sticky='nsew')
                cue_tree.heading('idx',  text='#')
                cue_tree.heading('time', text='Time')
                cue_tree.heading('text', text='Text')
                cue_tree.heading('note', text='Note')
                cue_tree.column('idx',  width=40,  minwidth=30, anchor='center')
                cue_tree.column('time', width=180, minwidth=140)
                cue_tree.column('text', width=340, minwidth=180)
                cue_tree.column('note', width=140, minwidth=90)
                # ⚠️ Colour only — flagged rows stay in the list and stay
                # selectable. The flag is a hint about where to look first,
                # never a filter (docs/OCR_REVIEW_PANE.md).
                # flag_lost is the loudest on purpose: a bitmap that had text
                # and OCR'd to nothing is the only failure here with no other
                # symptom. Blank frames are normally dropped before display.
                # ⚠️⚠️ COLOUR-BLIND SAFE PALETTE. Tony is colour blind
                # (2026-09-13). The original palette was four pale
                # red/orange/yellow tints — exactly the range red-green CVD
                # compresses — and simulated, flag_empty / flag_junk /
                # flag_short collapsed into ONE pale yellow-green barely
                # distinct from a white row.
                #
                # ⭐⭐ THE RULE THAT ACTUALLY DECIDES — Tony, 2026-09-19:
                #   "it's not so much the color as it is the text underneath.
                #    If we have a line highlighted in red, I can't read the
                #    text underneath. Other darkish colors do the same, browns,
                #    navy blue, etc... So we could use tans, grays, yellow,
                #    pink."
                # The constraint is READABILITY, i.e. LUMINANCE: a row
                # background must be light enough that BLACK TEXT on it stays
                # readable. It is NOT primarily about hue. Note his safe list
                # is not a hue list — every colour on it is light. Separation
                # between rows still matters (can he tell two rows apart) but
                # it is the SECOND test, not the first.
                #
                # ⛔⛔ THE "22.5 MINIMUM SEPARATION" THIS COMMENT USED TO CLAIM
                # WAS NEVER TRUE. It was a design target written down mid-work
                # and then quoted back as a result. Measured 2026-09-19 with
                # the same simulation that chose these colours, the live
                # palette's real internal minimum is 4.5, and 9 of 28 pairs
                # fall below 22.5:
                #     flag_empty/white_row 4.5   flag_junk/flag_short  6.3
                #     flag_empty/flag_ocr  8.0   music/colon           8.0
                # Believing it cost a day: a search returned a best pair at
                # 20.6, the palette was declared "full", and a whole feature
                # was tabled on a bar nine shipped pairs already fail.
                # ⛔ Do not reinstate a numeric bar here without MEASURING the
                # live palette in the same breath.
                #
                # ⛔ Do not "tidy" these back into a pastel set of one hue.
                #
                # ⚠️⚠️ flag_lost IS DELIBERATELY RED AND IS EXEMPT FROM THE
                # READABILITY RULE ABOVE. Red is the one colour Tony cannot
                # read black text on (4.94:1 simulated protanopia, vs 10.5-18.8
                # for every other row here), so this looks like a bug and has
                # been "found" as one. It is not. Tony, 2026-09-19:
                #   "leave the red....those are lines that need to be addressed
                #    so keeping them red is fine. They are typically empty until
                #    I add the text that belongs in them."
                # flag_lost fires when a bitmap HAD ink and OCR returned
                # nothing — so the row's text cell is EMPTY. There is no black
                # text under the red to be unreadable, and once he types the
                # missing line in, the cue is no longer flagged. The red is
                # pure alarm, which is exactly what this row needs to be.
                # ⭐ General lesson: contrast only matters where there IS text.
                # ⛔ Do not "fix" this colour.
                cue_tree.tag_configure('flag_lost',  background='#e06666',
                                       foreground='#000000')
                cue_tree.tag_configure('flag_empty', background='#f2f2f2')
                cue_tree.tag_configure('flag_junk',  background='#ffd9a0')
                cue_tree.tag_configure('flag_short', background='#fff2b2')
                # A named correction ("Iike -> like?"), so it reads as a
                # suggestion to check rather than a warning to fear.
                # ⚠️ Violet, deliberately OFF the blue that music uses.
                cue_tree.tag_configure('flag_ocr',   background='#d9c2f0')
                # ⭐ Tony asked for a blue BACKGROUND instead of coloured text
                # — he could barely see the green. Blue is also the one hue
                # that stays distinct under every common form of CVD.
                # ⚠️ Music now takes the background channel, so a cue that is
                # both musical AND flagged shows the FLAG colour (the flag tag
                # comes first in the tag tuple and wins). The music signal is
                # not lost: every music cue also carries a ♪ in the Note
                # column, which is colour-independent. Never rely on colour
                # alone for something that has to be noticed.
                cue_tree.tag_configure('music',      background='#8fbcff')
                # ⭐ Tony, 2026-09-13: "those two little dots are a little hard
                # to see. I don't mind having the whole line highlighted. It's
                # a pretty rare occurrence so it won't be distracting or become
                # noise." Right on the frequency — 1 cue in 102.
                # ⚠️ Teal, CHOSEN BY MEASUREMENT against every other row colour
                # under all three CVD simulations: worst-case separation 28.2,
                # against the palette's own baseline of 22.5. Mint (#a8e6c0)
                # scored higher at 32.3 but is plainly green, and green is
                # exactly the hue he cannot see — teal reads blue-green, and
                # blue is the safe one. Grey scored well and was rejected for
                # meaning "disabled" rather than "look here".
                cue_tree.tag_configure('colon',      background='#7fd8c8')
                # ⭐ Tony, 2026-09-18/19 — bring the main editor's spelling and
                # ALL-CAPS detectors into the OCR pane, where the text is next
                # to the frame it was read from.
                # ⚠️ NOT the main tree's colours. TAG_SPELL is #f5c6cb and
                # TAG_CAPS is #d7c4f2 (lavender), and #d7c4f2 sits right on top
                # of this pane's flag_ocr #d9c2f0 — copying them across would
                # have made two different meanings the same colour.
                # ⭐ Both chosen under the readability rule above (light enough
                # for black text) and then checked for separation, in that
                # order. Tony approved them by eye, which is the real test:
                #   "I like the colors you chose... all of those colors will
                #    work and I can read what is underneath them."
                #     pink #f7b8c8  contrast 13.1:1  nearest existing 6.0
                #     tan  #e8d0a8  contrast 15.0:1  nearest existing 8.1
                # (both above the palette's real 4.5 floor — see above)
                cue_tree.tag_configure('spelling',   background='#f7b8c8')
                cue_tree.tag_configure('allcaps',    background='#e8d0a8')
                # ⚠️ Deliberately the SAME pink as 'spelling' — a mid-word
                # capital IS a wrong word, so a second colour would be a
                # distinction without a difference. The Note column separates
                # them (`cap: lI` vs `sp: beheves`). See cue_midword_capital.
                cue_tree.tag_configure('midcap',     background='#f7b8c8')
                cue_scroll = ttk.Scrollbar(cue_frame, orient='vertical',
                                            command=cue_tree.yview)
                cue_scroll.grid(row=0, column=1, sticky='ns')
                cue_tree.configure(yscrollcommand=cue_scroll.set)

                # ⚠️ Read the prefs file ONCE here. Both the filter ticks and
                # the log-pane toggle come out of it, and load_module_prefs
                # reads two files off disk on every call.
                _saved_ui = load_module_prefs('subtitle_editor') or {}

                def _save_ui_pref(key, value):
                    """Persist one review-pane preference immediately.

                    ⚠️ On CHANGE, not on close — this monitor is destroyed by
                    Close, by Load into Editor, and by the WM, and a
                    save-on-close would be skipped by most of those.
                    ⚠️ save_module_prefs writes BOTH stores; writing one leaves
                    the other stale (the Fix-ALL-CAPS split, 3.19.3).
                    """
                    try:
                        prefs = load_module_prefs('subtitle_editor') or {}
                        prefs[key] = value
                        save_module_prefs('subtitle_editor', prefs)
                    except Exception:
                        pass        # a prefs failure must never break the pane

                def _toggle_log():
                    """Show/hide the log pane, giving its height to the cues.

                    ⚠️ grid_remove(), not grid_forget() — remove REMEMBERS the
                    row/column options so re-showing restores the layout
                    exactly. grid_forget() drops them and the pane comes back
                    in the wrong place.

                    ⚠️ The row weight has to move too. Leaving row 4 at weight=1
                    holds the space open with nothing in it, which is the whole
                    problem Tony was asking to solve.
                    """
                    on = show_log_var.get()
                    if on:
                        log_frame.grid()
                        main_f.rowconfigure(4, weight=1)
                    else:
                        log_frame.grid_remove()
                        main_f.rowconfigure(4, weight=0)
                    _save_ui_pref('show_log', on)

                # ── Filter / tidy row, under the list ──
                tool_f = ttk.Frame(cue_frame)
                tool_f.grid(row=1, column=0, columnspan=2, sticky='ew',
                            pady=(4, 0))
                ttk.Label(tool_f, text="Show:").pack(side='left')
                filter_var = tk.StringVar(value=FILTER_ALL)
                filter_box = ttk.Combobox(tool_f, textvariable=filter_var,
                                          values=OCR_FILTERS, state='readonly',
                                          width=14)
                filter_box.pack(side='left', padx=(4, 8))
                filter_count = ttk.Label(tool_f, text="", foreground='gray')
                filter_count.pack(side='left')

                # ── Hide the log to give the cue list its height ──
                # Tony, 2026-09-13: "a way to hide the log file to claim that
                # real estate at the bottom of the window... every little bit
                # helps when you are scanning subtitles." Sits with the other
                # VIEW controls rather than by the log itself, because that is
                # where his attention already is while proofreading.
                show_log_var = tk.BooleanVar(
                    value=bool(_saved_ui.get('show_log', True)))
                show_log_cb = ttk.Checkbutton(
                    tool_f, text="Log", variable=show_log_var,
                    command=lambda: _toggle_log())
                show_log_cb.pack(side='left', padx=(12, 0))
                # Blank frames go automatically; whatever is left is a bitmap
                # OCR couldn't read, so the label says "unreadable", not
                # "empty" — the button discards real subtitles.
                remove_empty_btn = ttk.Button(
                    tool_f, text="Discard Unreadable", state='disabled',
                    command=lambda: _remove_empty_cues())
                remove_empty_btn.pack(side='right')

                # ── Post-processing filters, in the review pane ──
                # ⭐ Tony, 2026-09-13: the filters he meant were these — Remove
                # HI, Remove Tags, the standard post-processing set — applied
                # HERE, while the bitmaps are still alive, so he can see what a
                # filter did and undo it by hand before anything is saved.
                # ⚠️ Reuses SubtitleFilterPanel: one definition of the filter
                # set for every tool. Do NOT hand-roll a second list here; a
                # duplicated filter list is the exact failure the shared panel
                # was built to end (see its module docstring).
                from .subtitle_filter_panel import SubtitleFilterPanel

                # ⚠️ Holder, not the name directly: SubtitleFilterPanel calls
                # on_change from inside __init__ (via _refresh_button), so
                # `filter_panel` is not bound yet on the first call. Referencing
                # it there raises NameError, which the except below would
                # swallow — leaving a save path that looks wired up and isn't.
                _panel = []

                def _save_filter_prefs():
                    """Persist the tick boxes the moment they change.

                    ⚠️ Saved on CHANGE, not on close. This monitor can be
                    destroyed at any point — Close, Load into Editor, or the
                    window being shut mid-OCR — and a save-on-close would be
                    skipped by most of those paths. Tony: "the filter selects
                    don't persist between file loads" (2026-09-13).

                    ⚠️ save_module_prefs writes BOTH stores. Writing one leaves
                    the other stale, which is how a Fix-ALL-CAPS tick could be
                    set in one place and read back as off in another (3.19.3).
                    """
                    if not _panel:
                        return          # first call, from inside __init__
                    _save_ui_pref('ocr_filters', _panel[0].get_prefs())

                _saved_filters = _saved_ui.get('ocr_filters', {})
                filter_panel = SubtitleFilterPanel(
                    mon, app, tool_f, side='right',
                    saved=_saved_filters,
                    on_change=_save_filter_prefs,
                    title="OCR Post-Processing Filters",
                    blurb=("Applied to the cues below, with the bitmaps still\n"
                           "attached — check the result and edit by hand\n"
                           "before saving."))
                _panel.append(filter_panel)
                apply_filters_btn = ttk.Button(
                    tool_f, text="Apply Filters", state='disabled',
                    command=lambda: _apply_filters())
                apply_filters_btn.pack(side='right', padx=(0, 4))
                # One undo level, shared by the filters AND cue deletion.
                # Both are destructive and the only other way back is
                # re-running OCR, which is minutes per episode.
                # ⚠️ Deliberately ONE snapshot for both — two independent
                # one-level undos in the same pane would have the button
                # restoring whichever action the other had not recorded.
                filter_undo = [None]
                undo_filters_btn = ttk.Button(
                    tool_f, text="Undo", state='disabled',
                    command=lambda: _undo_filters())
                undo_filters_btn.pack(side='right', padx=(0, 4))
                # Rebuild on change; the handler stores true cue indices, so
                # switching filters can never reorder or mis-target a cue.
                filter_box.bind('<<ComboboxSelected>>',
                                lambda e: _rebuild_cue_tree())

                # Set once OCR finishes — telling someone how to edit while
                # the list is still filling would be telling them to do
                # something that does not work yet.
                hint_label = ttk.Label(cue_frame, text="", foreground='gray')
                hint_label.grid(row=2, column=0, columnspan=2, sticky='w',
                                pady=(3, 0))

                # ── Review: click a cue, see the bitmap it was read from ──
                # tree item id -> (img_path, text, start, end). Populated as
                # rows are inserted during the run; survives afterwards because
                # OCR is called with for_review=True, which keeps the bitmaps.
                _row_bitmap = {}

                def _show_cue_bitmap(_event=None):
                    """Display the selected cue's source bitmap and text."""
                    sel = cue_tree.selection()
                    if not sel:
                        return
                    entry = _row_bitmap.get(sel[0])
                    if not entry:
                        return
                    img_p, txt, s_t, e_t = entry
                    if _has_pil and img_p and os.path.exists(img_p):
                        try:
                            pil_img = Image.open(img_p)
                            pil_img.thumbnail((320, 80), Image.LANCZOS)
                            photo = ImageTk.PhotoImage(pil_img)
                            img_label.configure(image=photo, text='')
                            img_label._photo = photo
                        except Exception:
                            img_label.configure(image='', text='[error]')
                    else:
                        # The dir is gone once the review has been released —
                        # say so rather than showing a stale image.
                        img_label.configure(image='', text='[bitmap released]')
                    _set_ocr_text(txt or '')
                    time_label.configure(text=f"{s_t} → {e_t}")

                cue_tree.bind('<<TreeviewSelect>>', _show_cue_bitmap)

                def _release_bitmaps():
                    """Delete the kept bitmaps. The review is over.

                    ⚠️ for_review=True handed us ownership of the temp dir, so
                    nothing else will clean it up. Saving or opening the result
                    is the action that ends the review
                    (docs/OCR_REVIEW_PANE.md), and closing the window counts
                    too — otherwise a cancelled run leaks a few hundred MB of
                    bitmaps for the rest of the session.
                    """
                    cues = ocr_result[0]
                    d = getattr(cues, 'bitmap_dir', None) if cues else None
                    if not d:
                        return
                    try:
                        import shutil as _sh
                        _sh.rmtree(d, ignore_errors=True)
                    except Exception:
                        pass
                    try:
                        cues.bitmap_dir = None
                    except Exception:
                        pass

                # ⚠️ Bound to <Destroy> rather than patched into each
                # `mon.destroy` call site — there are five of them (Close,
                # cancel, save, load, WM close) and a missed one leaks the
                # bitmap dir silently. Guard on event.widget so child-widget
                # destroys don't trigger it.
                def _on_mon_destroy(event):
                    if event.widget is mon:
                        _release_bitmaps()
                        # ⚠️ The Log panel _trace writes into belongs to THIS
                        # window, which is destroyed independently of the
                        # editor — so the holder's lifetime is mon's, not the
                        # editor's. Left stale, _log would hit a dead widget,
                        # swallow the TclError itself, and _trace would return
                        # as though it had logged: the message silently gone.
                        # That is the swallowed-error shape this codebase has
                        # been bitten by before.
                        _editor_log[0] = None

                # ⚠️ add='+': without it this REPLACED the size-remembering
                # <Destroy> handler bound when the window was built.
                mon.bind('<Destroy>', _on_mon_destroy, add='+')

                # ── Review: edit a cue's text in place ────────────────────
                # tree item id -> index into ocr_result[0]. Built by
                # _rebuild_cue_tree once OCR has finished, so the mapping is
                # exact by construction. ⚠️ Reconciling the LIVE rows against
                # the final cue list was the alternative and it is subtly wrong
                # — live rows skip ghosts and empties, so their positions do
                # not correspond to cue indices.
                _row_cue = {}

                def _write_cue_text(idx, item, new_text):
                    """Commit new text to cue `idx` and redraw row `item`."""
                    cues = ocr_result[0]
                    if idx is None or not cues or idx >= len(cues):
                        return False
                    new_text = (new_text or '').strip('\n')
                    if new_text == cues[idx].get('text', ''):
                        return False
                    cues[idx]['text'] = new_text
                    cues[idx]['edited'] = True
                    # ⚠️ Editing after a Save makes the file stale again. Without
                    # this the close guard would see saved=True and wave the
                    # window shut on work done since — a warning that is right
                    # once and then silently wrong for the rest of the session.
                    # ⚠️ Resolves at call time; _ocr_kept is defined further
                    # down in the same closure, like _rebuild_cue_tree.
                    _ocr_kept['saved'] = False
                    # A cue that was empty and now has text is no longer empty,
                    # so its flag must be recomputed rather than left stale.
                    cues[idx]['empty'] = not new_text.strip()
                    # ⭐ RESCAN THE WHOLE LIST, then repaint every row IN PLACE.
                    # Tony, 2026-10-04: after a manual name fix he had to toggle
                    # Highlight Spelling off and on to see the rest flagged. The
                    # scans are whole-list: drop_recurring_words hides a word
                    # seen 3+ times as a probable name, so fixing two of five
                    # "Teal'k" drops the count and the other three SHOULD light
                    # up — but only this row was ever redrawn.
                    # ⚠️ In place, NOT _rebuild_cue_tree: that calls
                    # _end_inline, which is how we got here (recursion), and it
                    # re-creates every item, losing his place in the list.
                    # Resolves at call time, like _ocr_kept above.
                    _run_review_scans()
                    for _it, _ci in list(_row_cue.items()):
                        if _it != item:
                            _refresh_row(_it, _ci)
                    _refresh_row(item, idx)
                    _row_bitmap[item] = (cues[idx].get('img'), new_text,
                                         cues[idx].get('start', ''),
                                         cues[idx].get('end', ''))
                    _set_ocr_text(new_text)
                    status_label.configure(
                        text=f"Cue {cues[idx].get('index', idx + 1)} edited")
                    return True

                # ── Inline cell editing ──────────────────────────────────
                # Double-click a cue's Text cell to edit it in place; click
                # any other cue (or anywhere else) to commit. No Apply button.
                #
                # ⚠️ A tk.Text, not an Entry. Subtitle cues are frequently two
                # lines — the list renders them 'line one ⏎ line two' — and an
                # Entry would silently flatten that on the first edit.
                _inline = {'w': None, 'item': None}

                def _end_inline(save=True):
                    w = _inline['w']
                    if w is None:
                        return
                    item = _inline['item']
                    text = None
                    if save:
                        try:
                            text = w.get('1.0', 'end-1c')
                        except tk.TclError:
                            text = None
                    # Clear state BEFORE destroying: destroy fires <FocusOut>,
                    # which re-enters here and would commit twice.
                    _inline['w'] = None
                    _inline['item'] = None
                    try:
                        w.destroy()
                    except tk.TclError:
                        pass
                    if save and text is not None and item is not None:
                        _write_cue_text(_row_cue.get(item), item, text)

                def _begin_inline(event):
                    # Any editor already open commits first — that is what
                    # makes "click another cue" work as the commit gesture.
                    _end_inline(True)
                    item = cue_tree.identify_row(event.y)
                    col = cue_tree.identify_column(event.x)
                    if not item or col != '#3':      # Text column only
                        return
                    idx = _row_cue.get(item)
                    if idx is None:
                        return   # live rows aren't backed by a cue yet
                    cues = ocr_result[0]
                    if not cues or idx >= len(cues):
                        return
                    bbox = cue_tree.bbox(item, col)
                    if not bbox:
                        return   # row scrolled out of view
                    x, y, w, h = bbox
                    cur = cues[idx].get('text', '') or ''
                    lines = max(1, cur.count('\n') + 1)
                    ed = tk.Text(cue_tree, wrap='none', height=lines,
                                 font=('Courier', 10), relief='solid',
                                 borderwidth=1, undo=True)
                    ed.place(x=x, y=y, width=w, height=h * lines)
                    ed.insert('1.0', cur)
                    ed.focus_set()
                    ed.mark_set('insert', '1.0')
                    ed.bind('<FocusOut>', lambda e: _end_inline(True))
                    ed.bind('<Escape>', lambda e: (_end_inline(False), 'break')[1])
                    ed.bind('<Control-Return>',
                            lambda e: (_end_inline(True), 'break')[1])

                    def _paste_over_selection(_event=None):
                        """Paste REPLACES the selection, as everywhere else.

                        ⚠️ Tk's default Text paste inserts at the cursor and
                        LEAVES THE SELECTION IN PLACE. Measured on Tk 8.6.14:
                        selecting "quick" in "the quick brown fox" and pasting
                        "REPLACED" gives "the quickREPLACED brown fox".
                        Highlight-and-replace is muscle memory from every other
                        editor, so this reads as the app eating your paste.
                        ⚠️ Cut is NOT affected — only paste. Tony, 2026-09-13.

                        ⚠️ clipboard_get() RAISES when the clipboard is empty
                        or holds non-text (an image copied from a browser), so
                        it must be guarded — an unhandled TclError here would
                        propagate out of the Tk callback.

                        ⚠️⚠️ autoseparators MUST be turned off around the pair.
                        edit_separator() on its own is not enough: the Text
                        widget inserts its OWN undo separator between the
                        delete and the insert, so Ctrl-Z after a paste undid
                        only the insert and left the text with the selection
                        deleted — worse than either outcome. Caught by testing
                        undo, not by reading.
                        """
                        try:
                            data = ed.clipboard_get()
                        except Exception:
                            return 'break'      # nothing pasteable; do nothing
                        if not data:
                            return 'break'
                        ed.edit_separator()
                        try:
                            auto = ed.cget('autoseparators')
                        except Exception:
                            auto = True
                        ed.configure(autoseparators=False)
                        try:
                            if ed.tag_ranges('sel'):
                                ed.delete('sel.first', 'sel.last')
                            ed.insert('insert', data)
                        finally:
                            ed.configure(autoseparators=auto)
                        ed.edit_separator()
                        return 'break'          # stop Tk's own paste running too

                    # ⚠️ Bind the VIRTUAL event, not <Control-v>. <<Paste>> is
                    # what Ctrl-V, Shift-Insert and the menu all raise, so one
                    # binding covers every route; binding the keystroke alone
                    # would leave the others still broken.
                    ed.bind('<<Paste>>', _paste_over_selection)
                    _inline['w'] = ed
                    _inline['item'] = item

                cue_tree.bind('<Double-1>', _begin_inline)
                # ⚠️ Bound on the TREE, not the window: the inline editor is a
                # Text widget living inside the tree, and a window-level
                # binding would delete the selected CUE while he is pressing
                # Delete to remove a character mid-edit.
                cue_tree.bind('<Delete>', lambda e: _delete_selected_cues(e))
                cue_tree.bind('<BackSpace>', lambda e: _delete_selected_cues(e))

                def _teach_word(word, as_name, cue_idx):
                    """Add *word* to the user dictionary and redraw.

                    ⚠️⚠️ MIRRORS the Spell Check dialog's two buttons exactly
                    (_do_add_dict / _do_add_name above). One set of rules, two
                    doors into it — if these ever disagree, the same word is
                    known in one pane and unknown in the other, which reads as
                    the dictionary being broken.

                        Add to dictionary : custom_spell_words, case-INSENSITIVE
                        Add as name       : custom_cap_words CASE-SENSITIVE
                                            (it is the record of how the proper
                                            noun is really written) PLUS
                                            custom_spell_words

                    ⚠️ Unlike the dialog this NEVER rewrites a cue. The dialog
                    can apply a correction because the user typed one; here he
                    only said "this word is fine", which is not a licence to
                    touch his text. Propose, never apply.
                    """
                    try:
                        add_user_word(app, word, as_name)
                    except Exception:
                        pass        # advisory feature; never lose the review
                    _rebuild_cue_tree(select_cue=cue_idx)

                def _ignore_everywhere(word):
                    """Silence *word* in ALL THREE detectors for this review.

                    ⭐ Tony, 2026-11-18: *"If I wanted to ignore YOLO I would
                    have to select ignore twice for the same line."* YOLO is
                    both ALL CAPS and not in the dictionary, so the row read
                    "CAPS · sp: YOLO" and the menu offered it twice. Each
                    "Ignore" only cleared its own detector, leaving the other
                    flag standing. Intermittent because only a word that two
                    detectors BOTH dislike gets two menu entries.

                    "Ignore in this episode" means "stop showing me this
                    word", whichever menu he reached it from.

                    ⚠️ Each set keeps its own case rule. The caps set gets the
                    EXACT form, so ignoring "shield" still never silences
                    "SHIELD"; the caps scan only flags upper-case forms, so the
                    exact add is inert for a lower-case word.
                    """
                    review_ignore.add(word.lower())
                    review_caps_ignore.add(word)
                    review_ocr_ignore.add(word.lower())

                def _ignore_word(word, cue_idx):
                    _ignore_everywhere(word)
                    _rebuild_cue_tree(select_cue=cue_idx)

                def _teach_caps(word, cue_idx):
                    """Record an ALL-CAPS word as correctly cased, permanently.

                    ⚠️ Goes through add_user_word(as_name=True) — the SAME door
                    the Spell Check dialog and the spelling menu use. An acronym
                    is not a different kind of fact from a name: both are "this
                    is how the word is really written". One rule, one list.

                    ⭐ Side effect worth knowing and wanted: custom_cap_words
                    also protects a word from the Fix ALL CAPS filter, so
                    teaching LAPD here also stops it ever being lowercased to
                    "Lapd" in a batch run.
                    """
                    try:
                        add_user_word(app, word, as_name=True)
                    except Exception:
                        pass        # advisory feature; never lose the review
                    _rebuild_cue_tree(select_cue=cue_idx)

                def _ignore_caps(word, cue_idx):
                    _ignore_everywhere(word)
                    _rebuild_cue_tree(select_cue=cue_idx)

                def _teach_ocr_name(word, cue_idx):
                    """"Lorne is a name" — teach it and stop the OCR flag.

                    ⭐ Tony, 2026-09-29: *"Lorne is a name and I should be able
                    to add it to the names list."* The row showed
                    "Lorne -> Lome?" and the right-click menu said "No unknown
                    words in this cue", because `Lorne` is neither a
                    misspelling nor ALL CAPS — so both existing menu groups were
                    empty and there was nothing to click. Third detector, third
                    door; the first two were built on 09-19 and 09-20.

                    ⚠️ Goes through add_user_word(as_name=True), the SAME door
                    the Spell Check dialog and the spelling menu use — which now
                    also reaches the names DB, the only list check_confusions
                    consults. One rule, one list.

                    ⚠️ GLOBAL: a name taught here is never OCR-flagged again in
                    any episode. Tony agreed to that knowingly. Use "Ignore in
                    this episode" for a one-off he does not want to commit to.
                    """
                    try:
                        add_user_word(app, word, as_name=True)
                    except Exception:
                        pass        # advisory feature; never lose the review
                    _rebuild_cue_tree(select_cue=cue_idx)

                def _ignore_ocr(word, cue_idx):
                    _ignore_everywhere(word)
                    _rebuild_cue_tree(select_cue=cue_idx)

                def _apply_fix(bad, good, cue_idx, item):
                    """Replace *bad* with *good* in one cue. Undoable.

                    ⭐ Tony, 2026-09-30: *"When a word comes up that the app
                    thinks is misspelled or not capitalized, it would be nice to
                    have an option to change it automatically."*

                    ⚠️⚠️ THIS CROSSES A DELIBERATE RULE, AND NARROWLY. The pane
                    PROPOSES, NEVER APPLIES — `_teach_word` says so explicitly:
                    *"he only said 'this word is fine', which is not a licence
                    to touch his text."* The carve-out that already exists is
                    the Spell Check dialog, which MAY rewrite because the user
                    CHOSE the correction. A menu item naming the exact change
                    ("Change 'hirst' to 'Hirst'") is that same consent, so this
                    stays inside the rule. ⛔ An apply-to-all sweep is NOT, and
                    Tony has not asked for one. Do not add it.

                    ⚠️ Whole words only, case-sensitively. 'hirst' must not
                    match inside 'Hirstwood', and a case-insensitive replace
                    would rewrite the correctly-cased occurrences too.
                    """
                    cues = ocr_result[0]
                    if not cues or cue_idx is None or cue_idx >= len(cues):
                        return
                    old = cues[cue_idx].get('text') or ''
                    # ⚠️ Module-level and shared with the Subtitle Editor's
                    # version of this action. Do not inline a second regex.
                    new, why = apply_word_fix(old, bad, good)
                    if why:
                        status_label.configure(text=why)
                        return
                    import copy as _copy
                    filter_undo[0] = _copy.deepcopy(cues)   # one shared undo
                    undo_filters_btn.configure(state='normal')
                    _write_cue_text(cue_idx, item, new)     # marks edited, dirties save
                    _rebuild_cue_tree(select_cue=cue_idx)   # re-scan, or the flag persists
                    status_label.configure(text=f'Changed "{bad}" to "{good}" · Undo to restore')

                def _apply_fix_all(bad, good, cue_idx):
                    """Apply one named change to EVERY cue. Undoable as a unit.

                    ⭐ Tony, 2026-10-02: *"we added the ability to change the
                    misspelled word or name but it works line by line. Being
                    able to change all instances would really be helpful."*

                    ⚠️⚠️ THIS IS NOT THE SWEEP THE PANE FORBIDS, and the line
                    between them is worth keeping sharp. "PROPOSES, NEVER
                    FILTERS" guards against the app deciding what is wrong and
                    rewriting text Tony has never looked at. Here HE names the
                    exact substitution and the menu shows the COUNT before he
                    commits — it is one choice applied many times, not many
                    choices made on his behalf. ⛔ A "fix every flagged word in
                    this file" button would still be the forbidden thing.

                    ⚠️ ONE undo snapshot for the whole batch. Undoing 40 cues
                    one press at a time is not undo, it is penance.
                    """
                    cues = ocr_result[0]
                    if not cues:
                        return
                    import copy as _copy
                    snapshot = _copy.deepcopy(cues)
                    changed = 0
                    for i, c in enumerate(cues):
                        new_text, why = apply_word_fix(c.get('text') or '', bad, good)
                        if why:
                            continue        # no match here, or refused — skip it
                        c['text'] = new_text
                        c['edited'] = True
                        changed += 1
                    if not changed:
                        status_label.configure(text=f'"{bad}" not found')
                        return
                    # ⚠️ Only arm Undo once we KNOW something moved, and only
                    # dirty the save guard then too.
                    filter_undo[0] = snapshot
                    undo_filters_btn.configure(state='normal')
                    _ocr_kept['saved'] = False
                    _rebuild_cue_tree(select_cue=cue_idx)
                    status_label.configure(
                        text=f'Changed "{bad}" to "{good}" in {changed} cue'
                             f'{"s" if changed != 1 else ""} · Undo to restore')

                def _popup_dict_menu(event):
                    """Right-click a row: teach the dictionary its unknown words.

                    ⭐ Tony, 2026-09-19: the pane is where he actually reads, and
                    the only way to add a word was to load the cue into the main
                    editor and walk the Spell Check dialog to it. A dead end with
                    no visible way out (feedback_size-by-users-not-frequency).

                    ⚠️ A cue can hold more than one unknown word and the Note
                    column only shows the FIRST. A flat menu would therefore act
                    on a word he cannot see, so every word gets its own submenu
                    naming itself. One unknown word still gets a submenu — an
                    interface that changes shape between one and two items is
                    harder to learn than one that does not.
                    """
                    item = cue_tree.identify_row(event.y)
                    if not item:
                        return
                    cue_tree.selection_set(item)
                    idx = _row_cue.get(item)
                    if idx is None:
                        return
                    words = list(review_spell[1].get(idx) or [])
                    # ⭐ Tony, 2026-09-20. ALL-CAPS words are NOT spelling
                    # errors, so they never appeared in `words` and a caps-only
                    # row dead-ended on "No unknown words in this cue" — the
                    # exact rows carrying LAPD, which is 27% of every ALL-CAPS
                    # row in his Lucifer run.
                    # ⚠️ Filtered against the live list: a word he has already
                    # taught would still be in review_caps until the next
                    # rebuild, and offering to add it twice looks broken.
                    caps_words = sorted(w for w in (review_caps[1].get(idx) or ())
                                        if w not in _known_caps())
                    # ⭐ THE THIRD DETECTOR. flag_ocr rows are computed live by
                    # _flag_cue and have no holder to read, so ask the shared
                    # helper the same question the Note column asked. Tony,
                    # 2026-09-29: the row said "Lorne -> Lome?" and the menu
                    # said "No unknown words in this cue" — true, useless, and a
                    # dead end with no visible way out.
                    # ⚠️ Same helper, not a reimplementation: parsing the word
                    # back out of the note string would be a second opinion that
                    # can disagree with the first.
                    try:
                        _cue = (ocr_result[0] or [])[idx]
                        ocr_words = [w for w, _fix in ocr_suspect_words(
                            _cue.get('text') or '', review_ocr_ignore)]
                    except Exception:
                        ocr_words = []
                    # Don't offer a word twice when two detectors both caught it.
                    _seen = {w.lower() for w in words} | {w.lower() for w in caps_words}
                    ocr_words = [w for w in dict.fromkeys(ocr_words)
                                 if w.lower() not in _seen]
                    # ⭐ Wrong-case names, with the correction already worked out
                    # by miscased_name(). These were computed and discarded
                    # before 2026-10-01 — see review_names.
                    name_fixes = list(review_names.get(idx) or [])
                    # Pairs the OCR checks propose, e.g. ('I,000','1,000').
                    try:
                        _cue2 = (ocr_result[0] or [])[idx]
                        ocr_pairs = [(b, g) for b, g in ocr_suspect_words(
                            _cue2.get('text') or '', review_ocr_ignore)
                            if b.lower() not in _seen]
                    except Exception:
                        ocr_pairs = []
                    menu = tk.Menu(cue_tree, tearoff=0)
                    # ── Apply a correction ─────────────────────────────────
                    # ⚠️ FIRST in the menu and it NAMES BOTH WORDS. That naming
                    # is the consent that keeps this inside "propose, never
                    # apply" — he is choosing a specific change, not licensing
                    # the pane to edit his text.
                    _fixes, _fseen = [], set()
                    for b, g in name_fixes + ocr_pairs:
                        if b != g and (b, g) not in _fseen:
                            _fseen.add((b, g)); _fixes.append((b, g))
                    _all_cues = ocr_result[0] or []
                    for b, g in _fixes:
                        menu.add_command(
                            label=f'Change  "{b}"  →  "{g}"',
                            command=lambda b=b, g=g: _apply_fix(b, g, idx, item))
                        # ⭐ Directly beneath, exactly as Tony described it, and
                        # NAMING THE COUNT — "Change all 7" is a decision he can
                        # make; a bare "Change all" is a leap of faith.
                        # ⚠️ Only offered when it would do MORE than the line
                        # above; a second entry that does the same thing is
                        # noise.
                        _n = count_cues_with_word(_all_cues, b)
                        if _n > 1:
                            menu.add_command(
                                label=f'      …in all {_n} cues',
                                command=lambda b=b, g=g: _apply_fix_all(b, g, idx))
                    if _fixes:
                        menu.add_separator()
                    for w in caps_words:
                        sub = tk.Menu(menu, tearoff=0)
                        # ⚠️ Stored EXACTLY as it appears — custom_cap_words is
                        # case-sensitive and this word is the record of how the
                        # acronym is really written. It also shields it from the
                        # Fix ALL CAPS filter, which is wanted: LAPD must never
                        # be lowercased.
                        sub.add_command(
                            label=f'"{w}" is correct — stop flagging it',
                            command=lambda w=w: _teach_caps(w, idx))
                        sub.add_command(
                            label=f'Ignore "{w}" in this episode',
                            command=lambda w=w: _ignore_caps(w, idx))
                        menu.add_cascade(label=f'{w}   (ALL CAPS)', menu=sub)
                    for w in ocr_words:
                        sub = tk.Menu(menu, tearoff=0)
                        # ⚠️ "Add to the names list" is offered ONLY for a word
                        # that could BE a name. The digit check flags tokens
                        # like "I,000", and add_user_name() correctly refuses a
                        # non-alphabetic token — so offering it there would be a
                        # menu item that silently does nothing, which is worse
                        # than no menu item at all.
                        # ⚠️ "is a name", not "is correct": the action writes to
                        # the NAMES DB, which is the list check_confusions
                        # consults. "Correct" would imply a dictionary add, a
                        # different list with different effects.
                        if w.replace("'", '').replace('’', '').isalpha():
                            sub.add_command(
                                label=f'"{w}" is a name — '
                                      f'add it to the names list',
                                command=lambda w=w: _teach_ocr_name(w, idx))
                        sub.add_command(
                            label=f'Ignore "{w}" in this episode',
                            command=lambda w=w: _ignore_ocr(w, idx))
                        menu.add_cascade(label=f'{w}   (OCR suspect)', menu=sub)
                    if ocr_words and (caps_words or words):
                        menu.add_separator()
                    if caps_words and words:
                        menu.add_separator()
                    if not words and not caps_words and not ocr_words and not _fixes:
                        # ⚠️ Shown, not hidden. A menu that silently refuses to
                        # appear reads as a broken right-click; this says why.
                        # Rows flagged only for ALL-CAPS or a mid-word capital
                        # land here, and correctly — "lI" is an OCR error, not a
                        # word to teach.
                        menu.add_command(
                            label="No unknown words in this cue",
                            state='disabled')
                    for w in words:
                        sub = tk.Menu(menu, tearoff=0)
                        sub.add_command(
                            label=f'Add "{w}" to dictionary',
                            command=lambda w=w: _teach_word(w, False, idx))
                        sub.add_command(
                            label=f'Add "{w}" as a name',
                            command=lambda w=w: _teach_word(w, True, idx))
                        sub.add_separator()
                        sub.add_command(
                            label=f'Ignore "{w}" in this episode',
                            command=lambda w=w: _ignore_word(w, idx))
                        menu.add_cascade(label=w, menu=sub)
                    # ⭐ Always available, even when the cue has nothing to
                    # teach — Tony needs the full list reachable from here, not
                    # only the words this particular row happens to flag.
                    menu.add_separator()
                    menu.add_command(label="Dictionary, Names & Acronyms…",
                                     command=_show_dict_editor)

                    # ⚠️⚠️ DO NOT PUT grab_release() IN A `finally` HERE. That is
                    # the documented Tkinter idiom and it is wrong for a menu
                    # you want to dismiss by clicking away, which cost Tony
                    # real time on 2026-09-29: *"getting rid of the edit popup
                    # isn't easy. I should be able to just click outside of it
                    # and have it go away but it doesn't always work that way."*
                    #
                    # tk_popup() POSTS THE MENU AND RETURNS IMMEDIATELY — it
                    # does not block until the menu closes. So `finally` runs a
                    # moment later and tears down the grab the menu needs in
                    # order to see a click outside itself. Left ungrabbed, a
                    # posted menu only closes if the window manager happens to
                    # deliver the click somewhere useful, which is exactly why
                    # it was intermittent rather than broken.
                    #
                    # ⚠️ The grab still MUST be released — the original note was
                    # right, an abandoned grab locks the pointer out of the pane
                    # on some window managers. So release it when the menu is
                    # actually gone, not before.
                    def _release_when_gone():
                        try:
                            if menu.winfo_exists() and menu.winfo_ismapped():
                                cue_tree.after(150, _release_when_gone)
                                return
                        except tk.TclError:
                            pass        # window died under us; fall through
                        for _step in (menu.grab_release, menu.destroy):
                            try:
                                _step()
                            except tk.TclError:
                                pass
                    try:
                        menu.tk_popup(event.x_root, event.y_root)
                    except tk.TclError:
                        # Posting failed — release immediately or the grab leaks.
                        try:
                            menu.grab_release()
                        except tk.TclError:
                            pass
                    else:
                        cue_tree.after(150, _release_when_gone)

                # ⚠️ Bound here beside the other cue_tree bindings, though
                # _rebuild_cue_tree is defined further down — the name resolves
                # when the handler RUNS, by which point everything exists.
                cue_tree.bind('<Button-3>', _popup_dict_menu)

                _flag_cue = flag_ocr_cue     # module-level, unit-tested

                def _refresh_row(item, idx):
                    """Redraw one row from its cue."""
                    cues = ocr_result[0]
                    if not cues or idx >= len(cues):
                        return
                    cue = cues[idx]
                    tag, reason = _flag_cue(cue, review_ocr_ignore)
                    disp = (cue.get('text') or '').replace('\n', ' ⏎ ')
                    # ⚠️ A TEXT marker, not just colour. When a cue is both
                    # musical and flagged the flag wins the background, so
                    # without this the music highlight would silently vanish on
                    # exactly the rows worth looking at hardest. It also makes
                    # the feature work for someone who cannot separate the hues
                    # — never rely on colour alone for something that must be
                    # noticed.
                    if cue_has_music(cue):
                        reason = ('♪ ' + reason).strip()
                    # ⚠️ A marker in a FIXED COLUMN beats highlighting the
                    # character in place — a ttk.Treeview cannot style part of
                    # a cell anyway (tags colour the whole row), and a glyph
                    # that always lands in the same x-position is far easier to
                    # scan down than one buried at a random offset in the text.
                    # Colour-independent too, which matters here.
                    if cue_has_colon(cue):
                        reason = (': ' + reason).strip()
                    # ⭐ NAMES THE WORD, which is the whole point of putting
                    # these in the Note column instead of on the row. "break: of"
                    # sends him to the exact spot; a coloured row could only say
                    # "something is odd here". Same for "sp:".
                    _midcap = cue_midword_capital(cue)
                    if _midcap:
                        reason = (f'cap: {_midcap} · ' + reason).strip(' ·')
                    if idx in review_spell[0]:
                        _bad = review_spell[1].get(idx) or []
                        reason = (('sp: ' + _bad[0] if _bad else 'sp')
                                  + ' · ' + reason).strip(' ·')
                    if idx in review_caps[0]:
                        reason = ('CAPS · ' + reason).strip(' ·')
                    # ⭐ NAMES THE CORRECTION, like the OCR flags do — "name:
                    # hirst -> Hirst" is checkable at a glance against the
                    # bitmap, where a bare "name" would send him hunting.
                    _nf = review_names.get(idx) or []
                    if _nf:
                        reason = (f'name: {_nf[0][0]} -> {_nf[0][1]}'
                                  + ' · ' + reason).strip(' ·')
                    if cue.get('edited'):
                        reason = (reason + ' · edited').strip(' ·')
                    cue_tree.item(item,
                                  values=(cue.get('index', idx + 1),
                                          f"{cue.get('start','')} → "
                                          f"{cue.get('end','')}",
                                          disp, reason),
                                  # ⚠️ PRECEDENCE: flag > midcap > colon >
                                  # spelling > allcaps > music. The first tag
                                  # carrying `background` wins, so order is by
                                  # RARITY — a flag is a problem (rare,
                                  # urgent); the rest measured on Tony's
                                  # 93-episode Lucifer REMUX run (89,858 cues,
                                  # 2026-09-20), which is a real finished job
                                  # rather than a sample:
                                  #
                                  #     mid-word capital   0.03 / episode
                                  #     colon              0.6  / episode
                                  #     ALL-CAPS           5.4  / episode
                                  #     spelling          ~26   / episode
                                  #     music              28%  of cues, ambient
                                  #
                                  # ⚠️ An earlier version of this comment said
                                  # ALL-CAPS was "~41/episode". That came from
                                  # ONE episode of an older WEB-DL rip and was
                                  # generalised from n=1 — the REMUX source is
                                  # far cleaner. ⛔ Do not quote a per-episode
                                  # rate here without saying which corpus it
                                  # came from; the same show measures 8x apart
                                  # between two sources.
                                  #
                                  # Whichever loses the background still keeps
                                  # its Note-column marker, so nothing is lost.
                                  # ⚠️ 'midcap' and 'spelling' share ONE colour
                                  # on purpose (see cue_midword_capital), so
                                  # their relative order is invisible — but it
                                  # is still correct, and it matters if they
                                  # are ever split apart.
                                  # ⛔ A "stranded line break" marker (line 1
                                  # ending on an article or preposition) was
                                  # built and REMOVED the same day. It was
                                  # measured, correct, and still wrong — Tony,
                                  # 2026-09-19, after using the real pane:
                                  # "I think we need to remove the break
                                  # flag....it's cluttering." At ~8 rows an
                                  # episode, "you could have wrapped that
                                  # better" is nagging, not helping. A signal
                                  # being ACCURATE does not make it WELCOME.
                                  # ⛔ Do not rebuild it.
                                  tags=(((tag,) if tag else ())
                                        + (('midcap',) if _midcap else ())
                                        + (('colon',) if cue_has_colon(cue)
                                           else ())
                                        # ⚠️ A wrong-case name shares the
                                        # 'spelling' pink deliberately — same
                                        # reasoning as 'midcap' above. Tony is
                                        # colour blind; reusing a colour he
                                        # already reads beats inventing one,
                                        # and the Note column carries the
                                        # meaning in WORDS either way.
                                        + (('spelling',)
                                           if (idx in review_spell[0] or _nf)
                                           else ())
                                        + (('allcaps',) if idx in review_caps[0]
                                           else ())
                                        + (('music',) if cue_has_music(cue)
                                           else ())))

                _cue_passes_filter = cue_passes_ocr_filter   # module-level, tested

                def _run_review_scans():
                    """Recompute the whole-list review scans into the holders.

                    Cheap enough to run on every rebuild — measured 2026-09-19
                    on a 738-cue episode: 0.13s to construct the dictionary
                    (one-off, the import caches it) and 0.01s for the scan
                    itself. ⚠️ That mattered: the Subtitle Editor already has a
                    slow-open problem (detect_cc_types' 180s CC probe), and a
                    second expensive thing on the same path would have been
                    blamed on this feature forever.

                    ⚠️ Fails SOFT and stays silent. pyspellchecker is optional
                    — run_spell_highlight_scan offers to pip-install it, which
                    is right when Tony clicked Spell Check and wrong when he
                    merely opened a finished OCR run. A missing dictionary
                    costs the pink highlight; it must never cost the pane.
                    """
                    cues = ocr_result[0] or []
                    review_caps[0], review_caps[1] = scan_allcaps_words(
                        cues, list(_known_caps()) + list(review_caps_ignore))
                    review_spell[0], review_spell[1] = set(), {}
                    if not cues:
                        return
                    try:
                        from spellchecker import SpellChecker  # noqa: F401
                    except ImportError:
                        return          # no dictionary, no pink. Quietly.
                    try:
                        from .spell_checker import run_spell_highlight_scan
                        # ⚠️ name_fixes MUST be a dict. Passing the default None
                        # makes the scan compute the wrong-case pairs and drop
                        # them, which is how this feature stayed invisible here
                        # for five days after it shipped in the editor.
                        review_names.clear()
                        raw = run_spell_highlight_scan(app, mon, cues, set(),
                                                       name_fixes=review_names)
                        if review_names and review_ignore:
                            for _i in list(review_names):
                                keep = [(b, g) for b, g in review_names[_i]
                                        if b.lower() not in review_ignore]
                                if keep:
                                    review_names[_i] = keep
                                else:
                                    del review_names[_i]
                        if raw and review_ignore:
                            # ⚠️ Applied BEFORE drop_recurring_words, so a cue
                            # whose only remaining word was ignored disappears
                            # from the flags entirely instead of surviving as
                            # an empty entry.
                            raw = {i: [w for w in ws
                                       if w.lower() not in review_ignore]
                                   for i, ws in raw.items()}
                            raw = {i: ws for i, ws in raw.items() if ws}
                        if raw:
                            # ⚠️ The recurring-word filter is what makes this
                            # usable — without it every character name in the
                            # episode is a "misspelling". See drop_recurring_words.
                            review_spell[0], review_spell[1] = \
                                drop_recurring_words(cues, raw)
                    except Exception:
                        pass            # advisory only; never break the review

                def _rebuild_cue_tree(select_cue=None):
                    """Repopulate the list from the finished cue list.

                    *select_cue* is a TRUE cue index to land on instead of the
                    top — used by delete, so removing a run of junk does not
                    bounce the reviewer back to cue 1 after every keypress.

                    Live rows are a running commentary; this is the reviewable
                    record. Rebuilding also brings in the empty-OCR cues, which
                    the live view deliberately skips as ghost/noise.

                    ⚠️ _row_cue always stores the cue's TRUE index in
                    ocr_result[0], never the row's position. That is what keeps
                    editing correct while a filter is active — a filtered view
                    shows rows 1,2,3 but they may be cues 7,19,204, and an edit
                    must land on the cue, not the row.

                    ⚠️ Closes any open inline editor first. Rebuilding
                    invalidates every tree item id, so an editor left open
                    would commit into a row that no longer exists.
                    """
                    _end_inline(True)
                    cues = ocr_result[0]
                    if not cues:
                        return 0
                    # ⚠️ BEFORE the row loop. _refresh_row reads these holders,
                    # so scanning after the loop would paint the FIRST rebuild
                    # with the PREVIOUS scan's results — the classic
                    # off-by-one-rebuild that looks like a caching bug and only
                    # shows up after an edit.
                    _run_review_scans()
                    mode = filter_var.get()
                    for item in cue_tree.get_children():
                        cue_tree.delete(item)
                    _row_cue.clear()
                    _row_bitmap.clear()
                    flagged = 0
                    shown = 0
                    for i, cue in enumerate(cues):
                        if _flag_cue(cue, review_ocr_ignore)[0]:
                            flagged += 1
                        if not _cue_passes_filter(cue, mode):
                            continue
                        shown += 1
                        item = cue_tree.insert('', 'end', values=())
                        _row_cue[item] = i
                        _row_bitmap[item] = (cue.get('img'),
                                             cue.get('text', ''),
                                             cue.get('start', ''),
                                             cue.get('end', ''))
                        _refresh_row(item, i)
                    # ⭐ Back to the top. Tony, 2026-09-13: "When the OCR is
                    # finished, can we move back to the top of the file?" The
                    # live view scrolls to the BOTTOM as cues stream in, so the
                    # finished list opened at the end of the episode — the
                    # wrong place to start proofreading.
                    # ⚠️ Every rebuild, not just completion: switching the Show
                    # filter or applying post-processing replaces the list
                    # wholesale, and leaving the scroll position from a list
                    # that no longer exists lands you somewhere arbitrary.
                    # Selecting row one also populates the bitmap panel, so the
                    # pane opens ready to read rather than blank.
                    kids = cue_tree.get_children()
                    target = None
                    if kids and select_cue is not None:
                        # ⚠️ Find the first VISIBLE row at or after the target.
                        # With a filter active the wanted cue may not be on
                        # screen at all — landing on the next one that is
                        # keeps the reviewer moving forward, which is the
                        # whole point. Falls back to the last row when the
                        # deletion took everything below.
                        for item in kids:
                            if _row_cue.get(item, -1) >= select_cue:
                                target = item
                                break
                        if target is None:
                            target = kids[-1]
                    elif kids:
                        target = kids[0]
                    if target:
                        cue_tree.see(target)
                        cue_tree.selection_set(target)
                        cue_tree.focus(target)

                    # ⚠️ Say plainly when rows are being hidden. A filtered list
                    # that looks like the whole list is how you conclude a cue
                    # does not exist when it is merely out of view.
                    if mode != FILTER_ALL:
                        filter_count.configure(
                            text=f"showing {shown} of {len(cues)}")
                    else:
                        filter_count.configure(text=f"{len(cues)} cues")
                    return flagged

                def _apply_filters():
                    """Run the ticked post-processing filters over the cues.

                    ⚠️ WRITES BACK IN PLACE. apply_to_cues returns a NEW list,
                    but ocr_result[0] is held by identity everywhere in this
                    pane (and by the save path), so the result has to be
                    spliced into the same object — cues[:] = out.

                    ⚠️ Filters REMOVE cues, so every row->cue index mapping is
                    stale afterwards. _rebuild_cue_tree re-derives it from the
                    current list; nothing may touch _row_cue between the splice
                    and the rebuild.

                    ⚠️ One undo level is kept because this is destructive and
                    the alternative is re-running a multi-minute OCR. It is a
                    deep copy: a shallow one would alias the cue dicts and the
                    'undo' would restore the filtered text.
                    """
                    _end_inline(True)
                    cues = ocr_result[0]
                    if not cues:
                        return
                    if not filter_panel.active_filters() and \
                            not filter_panel.apply_sr.get():
                        status_label.configure(
                            text="No filters selected — open 🔧 Filters first")
                        return
                    # ⚠️⚠️ Filters drop any cue whose text is empty, which
                    # includes every unresolved OCR MISS — a bitmap that had
                    # text on it and read as nothing. Applying filters would
                    # therefore silently delete exactly the cues this pane
                    # exists to surface, and they are unrecoverable without
                    # re-running OCR. Measured, not assumed: Remove HI +
                    # Remove Tags over a review list takes them every time.
                    # Ask; never decide for him.
                    unread = [c for c in cues
                              if not (c.get('text') or '').strip()]
                    if unread and not messagebox.askyesno(
                            "Unread cues will be discarded",
                            f"{len(unread)} cue(s) still have a bitmap that OCR "
                            f"could not read.\n\nThe filters will DISCARD them, "
                            f"because they have no text. They are real "
                            f"subtitles.\n\nType them in first (double-click to "
                            f"edit), or continue and accept the gaps.\n\n"
                            f"Apply filters anyway?",
                            parent=mon, icon='warning', default='no'):
                        return
                    import copy as _copy
                    before_n = len(cues)
                    filter_undo[0] = _copy.deepcopy(cues)
                    try:
                        out = filter_panel.apply_to_cues([dict(c) for c in cues])
                    except Exception as e:
                        # ⚠️ The shared panel RAISES where sub_ripper's old copy
                        # swallowed — deliberately, so a throwing filter can't
                        # look like "nothing was selected". Say so and change
                        # nothing.
                        filter_undo[0] = None
                        status_label.configure(text=f"Filter failed: {e}")
                        _log(f"Filter error: {e}")
                        return
                    for n, c in enumerate(out, 1):
                        c['index'] = n
                    cues[:] = out
                    _rebuild_cue_tree()
                    undo_filters_btn.configure(state='normal')
                    lost_imgs = sum(1 for c in cues if 'img' not in c)
                    warn = (f"  ⚠ {lost_imgs} lost their bitmap"
                            if lost_imgs else "")
                    status_label.configure(
                        text=f"Filters applied — {before_n} → {len(cues)} "
                             f"cues{warn}")

                def _flush_cues_to_tmp():
                    """Re-write the temp .srt from the CURRENT cue list.

                    ⚠️⚠️ THE BUG THIS EXISTS TO KILL. tmp_srt is written ONCE,
                    the moment OCR finishes, before the review pane can be
                    touched. Save then did `shutil.copy2(tmp_srt.name, ...)` and
                    Load into Editor re-read the same file — so everything done
                    in the review pane was discarded: applied filters, and every
                    inline edit. Silently, and with a "Saved:" confirmation.

                    Tony found it through the filters (2026-09-13) because that
                    is a bulk visible change. A single retyped cue had been
                    vanishing exactly the same way and looked like it worked.

                    ⚠️ _end_inline(True) FIRST. An edit still open in the
                    overlay has not reached the cue dict yet, so flushing
                    without committing loses the very cue he is looking at.

                    ⚠️ Must be called by EVERY path that consumes tmp_srt —
                    Save, Load into Editor, and the partial/cancel versions of
                    both. A new consumer that forgets reintroduces the bug in
                    its most deniable form: correct-looking output, no error.
                    """
                    _end_inline(True)
                    cues_now = ocr_result[0]
                    if cues_now:
                        write_srt_file(cues_now, tmp_srt.name)

                def _delete_selected_cues(_event=None):
                    """Delete the selected cue(s). Undoable.

                    ⭐ Tony, 2026-09-13: "I need to be able to delete cues. Some
                    cues slip past the filter because a [ is mistaken for an I
                    or L so a cue like Iscreams] makes it past the filter."

                    ⚠️ Maps rows to TRUE cue indices via _row_cue, never row
                    position — with a filter active the visible rows are a
                    sparse view and deleting by position would remove entirely
                    different cues. Same hazard the inline editor guards.

                    ⚠️ Shares the filter Undo rather than adding a second undo
                    system. Two independent one-level undos in the same pane is
                    a trap: the button would restore whichever action the OTHER
                    one had not recorded.

                    ⚠️ No confirmation dialog. Deleting a cue is a deliberate
                    keypress on a selected row and it is undoable; a modal on
                    every one would make the common case tedious, which is how
                    people start clicking Yes without reading.
                    """
                    _end_inline(True)
                    cues = ocr_result[0]
                    if not cues:
                        return 'break'
                    idxs = [_row_cue[i] for i in cue_tree.selection()
                            if i in _row_cue]
                    if not idxs:
                        status_label.configure(text="Select a cue to delete")
                        return 'break'
                    import copy as _copy
                    filter_undo[0] = _copy.deepcopy(cues)
                    # ⚠️ Worked out BEFORE the delete, from the pre-delete
                    # length. Afterwards the indices have all shifted and the
                    # cue that followed the selection is no longer findable
                    # by the number it used to have.
                    nxt = index_after_delete(len(cues), idxs)
                    gone = delete_cues(cues, idxs)
                    # ⚠️ A deletion is unsaved work too. It leaves no 'edited'
                    # marker anywhere — the cue is simply gone — so without this
                    # the close guard could not see it at all.
                    _ocr_kept['saved'] = False
                    _rebuild_cue_tree(select_cue=nxt)
                    undo_filters_btn.configure(state='normal')
                    status_label.configure(
                        text=f"Deleted {gone} cue(s) — {len(cues)} remain "
                             f"· Undo to restore")
                    return 'break'

                def _undo_filters():
                    """Restore the snapshot taken before the last Apply."""
                    _end_inline(True)
                    snap = filter_undo[0]
                    if not snap:
                        return
                    ocr_result[0][:] = snap
                    filter_undo[0] = None
                    _rebuild_cue_tree()
                    undo_filters_btn.configure(state='disabled')
                    status_label.configure(
                        text=f"Filters undone — {len(ocr_result[0])} cues")

                def _remove_empty_cues():
                    """Drop the remaining empty cues. Destructive, on request.

                    ⚠️⚠️ Blank frames are ALREADY removed automatically when
                    OCR finishes. So anything this button can still see is an
                    empty cue whose bitmap HAD TEXT ON IT — a subtitle Tesseract
                    failed to read, which will not exist in the saved .srt.
                    That is why the confirmation says so in those words: the
                    old wording ("already excluded from any saved .srt") was
                    true and deeply misleading, because it made discarding a
                    lost line sound like tidying up.

                    Order is preserved and 'index' is renumbered so the # column
                    stays sensible. The bitmaps stay on disk until the window
                    closes, which costs nothing.
                    """
                    _end_inline(True)
                    cues = ocr_result[0]
                    if not cues:
                        return
                    empties = [c for c in cues
                               if not (c.get('text') or '').strip()]
                    if not empties:
                        status_label.configure(
                            text="No empty cues left — blanks are removed "
                                 "automatically")
                        return
                    if not messagebox.askyesno(
                            "Discard unreadable cues?",
                            f"{len(empties)} cue(s) have a bitmap with text on "
                            f"it that OCR could not read.\n\n"
                            f"These are real subtitles that will be MISSING "
                            f"from the saved file. Discarding them means "
                            f"accepting the gap — you can also type the text "
                            f"in by reading the bitmap.\n\n"
                            f"Discard them anyway?",
                            parent=mon, icon='warning', default='no'):
                        return
                    gone = drop_empty_cues(cues, blank_only=False)
                    _rebuild_cue_tree()
                    status_label.configure(
                        text=f"Discarded {gone} unreadable cue(s) — "
                             f"{len(cues)} remain")

                # ── Log window ──
                log_frame = ttk.LabelFrame(main_f, text="Log", padding=5)
                log_frame.grid(row=4, column=0, sticky='nsew', pady=(4, 0))
                log_frame.columnconfigure(0, weight=1)
                log_frame.rowconfigure(0, weight=1)

                log_text = tk.Text(log_frame, height=6, wrap='word',
                                   font=('Courier', 9), state='disabled',
                                   background='#1e1e1e', foreground='#d4d4d4',
                                   insertbackground='white')
                log_text.grid(row=0, column=0, sticky='nsew')
                log_scroll = ttk.Scrollbar(log_frame, orient='vertical',
                                           command=log_text.yview)
                log_scroll.grid(row=0, column=1, sticky='ns')
                # Apply the remembered show/hide state now that log_frame
                # exists. ⚠️ Must be AFTER creation — the checkbutton is built
                # further up (with the other view controls) and its command
                # closes over a name that does not exist yet at that point.
                _toggle_log()
                log_text.configure(yscrollcommand=log_scroll.set)

                # ── Cancel button ──
                btn_f = ttk.Frame(main_f)
                btn_f.grid(row=5, column=0, sticky='e', pady=(8, 0))

                def _kill_ocr_processes():
                    """Kill any running ffmpeg/ffprobe/tesseract children."""
                    try:
                        import psutil
                        current = psutil.Process()
                        for child in current.children(recursive=True):
                            try:
                                name = child.name().lower()
                                if any(n in name for n in
                                       ('ffmpeg', 'ffprobe', 'tesseract')):
                                    child.kill()
                            except Exception:
                                pass
                    except ImportError:
                        import os as _os
                        pid = _os.getpid()
                        for cmd in ('ffmpeg', 'ffprobe', 'tesseract'):
                            try:
                                subprocess.run(
                                    ['pkill', '-P', str(pid), '-f', cmd],
                                    capture_output=True, timeout=2)
                            except Exception:
                                pass

                def _do_cancel():
                    """Cancel OCR: set event, kill processes, keep window open."""
                    cancel_event.set()
                    _kill_ocr_processes()

                # Has this OCR run been disposed of somewhere it survives?
                # ⚠️ Saving and loading are the ONLY two ways out that keep the
                # work: everything else ends at mon.destroy() and the cues live
                # in a TEMP file, so the whole run goes with the window.
                _ocr_kept = {'saved': False, 'loaded': False}
                # True from the moment an OCR run starts until its results are on
                # screen. ⚠️ Not `t.is_alive()`: _do_retry starts its thread in a
                # LOCAL `t`, so the outer one goes stale after the first Retry.
                _ocr_running = [False]

                def _close_monitor():
                    """Close the OCR window, warning first if work would be lost.

                    ⭐ Tony, 2026-09-29: *"in the OCR preview, if you hit close,
                    it just....closes. It should remind the user that the
                    subtitles haven't been saved."*

                    ⚠️⚠️ WHAT IS ACTUALLY AT RISK IS THE WHOLE OCR RUN, not just
                    the hand edits. The cues live in tmp_srt, which Save COPIES
                    out and Load hands to the editor. Close it without doing one
                    of those and minutes of OCR go with it, silently.

                    ⚠️ Gated on the SAME thing the save path acts on — the cue
                    list and the two disposal flags — not on a separate "dirty"
                    notion that could drift out of step with it.

                    ⚠️ default='no': the safe answer must be the one you get by
                    hitting Return on a dialog you did not expect.
                    """
                    cues = ocr_result[0] or []
                    n = _real_cue_count(cues)
                    if n and not (_ocr_kept['saved'] or _ocr_kept['loaded']):
                        edited = sum(1 for c in cues if c.get('edited'))
                        what = f"{n} cue{'s' if n != 1 else ''}"
                        if edited:
                            what += (f", {edited} of them edited by hand"
                                     if edited != 1 else ", 1 edited by hand")
                        if not messagebox.askyesno(
                                "Close without saving?",
                                f"These subtitles have not been saved.\n\n"
                                f"{what} will be discarded, including the OCR "
                                f"run itself.\n\n"
                                f"Use \"Save\" to write an .srt, or \"Load into "
                                f"Editor\" to keep working on them.\n\n"
                                f"Close anyway?",
                                parent=mon, default='no'):
                            return
                    mon.destroy()

                def _do_retry():
                    """Re-run OCR with same file/stream (e.g. after adding rules)."""
                    nonlocal cancel_event
                    # Reset state
                    cancel_event = threading.Event()
                    ocr_result[0] = None
                    start_time[0] = _time.monotonic()
                    cue_count[0] = 0
                    progress_var.set(0)
                    status_label.configure(text="Restarting OCR...")
                    stats_label.configure(text="")
                    # Clear cue tree
                    for item in cue_tree.get_children():
                        cue_tree.delete(item)
                    # Clear log
                    try:
                        log_text.configure(state='normal')
                        log_text.delete('1.0', 'end')
                        log_text.configure(state='disabled')
                    except Exception:
                        pass
                    # Reset buttons
                    cancel_btn.configure(text="Cancel OCR", command=_do_cancel)
                    # Remove retry/save/load buttons if present
                    for widget in btn_f.winfo_children():
                        txt = ''
                        try:
                            txt = widget.cget('text')
                        except Exception:
                            pass
                        if txt in ('Retry', 'Save', 'Load into Editor'):
                            widget.destroy()
                    # Reload OCR rules (in case user added new ones)
                    from .subtitle_ocr import reload_ocr_rules
                    reload_ocr_rules()
                    # Start new OCR thread
                    t = threading.Thread(target=_ocr_thread, daemon=True)
                    t.start()

                cancel_btn = ttk.Button(btn_f, text="Cancel OCR",
                                        command=_do_cancel)
                cancel_btn.pack(side='right')

                def _show_ocr_rules():
                    """Show dialog to manage custom OCR replacement rules."""
                    from .subtitle_ocr import load_ocr_rules, save_ocr_rules

                    rules_win = tk.Toplevel(mon)
                    rules_win.title("Custom OCR Rules")
                    rules_win.geometry(scaled_geometry(rules_win, 520, 480))
                    rules_win.minsize(*scaled_minsize(rules_win, 400, 350))
                    rules_win.resizable(True, True)
                    app._center_on_main(rules_win)

                    ttk.Label(rules_win,
                              text="Find → Replace rules applied after Tesseract OCR.\n"
                                   "Add rules for characters Tesseract consistently misreads.",
                              padding=(10, 8)).pack(fill='x')

                    # ── Rules list ──
                    list_f = ttk.Frame(rules_win, padding=(10, 0, 10, 0))
                    list_f.pack(fill='both', expand=True)
                    list_f.columnconfigure(0, weight=1)
                    list_f.rowconfigure(0, weight=1)

                    cols = ('find', 'replace')
                    rules_tree = ttk.Treeview(list_f, columns=cols,
                                              show='headings', height=10)
                    rules_tree.grid(row=0, column=0, sticky='nsew')
                    rules_tree.heading('find', text='Find')
                    rules_tree.heading('replace', text='Replace')
                    rules_tree.column('find', width=200, minwidth=100)
                    rules_tree.column('replace', width=200, minwidth=100)
                    r_scroll = ttk.Scrollbar(list_f, orient='vertical',
                                             command=rules_tree.yview)
                    r_scroll.grid(row=0, column=1, sticky='ns')
                    rules_tree.configure(yscrollcommand=r_scroll.set)

                    # Load existing rules
                    current_rules = load_ocr_rules()
                    for find, replace in current_rules:
                        rules_tree.insert('', 'end', values=(find, replace))

                    # ── Add rule inputs ──
                    add_f = ttk.Frame(rules_win, padding=(10, 8))
                    add_f.pack(fill='x')

                    ttk.Label(add_f, text="Find:").pack(side='left')
                    find_var = tk.StringVar()
                    find_entry = ttk.Entry(add_f, textvariable=find_var, width=15)
                    find_entry.pack(side='left', padx=(4, 8))

                    ttk.Label(add_f, text="Replace:").pack(side='left')
                    replace_var = tk.StringVar()
                    replace_entry = ttk.Entry(add_f, textvariable=replace_var,
                                              width=15)
                    replace_entry.pack(side='left', padx=(4, 8))

                    def _add_rule():
                        f = find_var.get()
                        r = replace_var.get()
                        if f:
                            rules_tree.insert('', 'end', values=(f, r))
                            find_var.set('')
                            replace_var.set('')
                            find_entry.focus()

                    ttk.Button(add_f, text="Add", width=6,
                               command=_add_rule).pack(side='left', padx=(4, 0))
                    find_entry.bind('<Return>', lambda e: _add_rule())
                    replace_entry.bind('<Return>', lambda e: _add_rule())

                    # ── Buttons ──
                    btn_frame = ttk.Frame(rules_win, padding=(10, 4, 10, 10))
                    btn_frame.pack(fill='x')

                    def _delete_selected():
                        sel = rules_tree.selection()
                        for item in sel:
                            rules_tree.delete(item)

                    def _save_and_close():
                        rules = []
                        for item in rules_tree.get_children():
                            vals = rules_tree.item(item, 'values')
                            if vals and vals[0]:
                                rules.append((vals[0], vals[1]))
                        save_ocr_rules(rules)
                        from .subtitle_ocr import reload_ocr_rules
                        reload_ocr_rules()
                        rules_win.destroy()
                        # ⚠️ Was `if progress_callback: _progress_queue.put(...)`
                        # — copy-pasted from subtitle_ocr.py, where those exist.
                        # Neither exists here, so this raised NameError every
                        # time. It sits AFTER rules_win.destroy(), so the rules
                        # did save and the window did close: the only visible
                        # effect was a missing log line plus a traceback in the
                        # log. Which is why it survived. (2026-08-08)
                        app.add_log(
                            f"OCR rules updated ({len(rules)} rules)", 'INFO')

                    ttk.Button(btn_frame, text="Delete Selected",
                               command=_delete_selected).pack(side='left')
                    ttk.Button(btn_frame, text="Save & Close",
                               command=_save_and_close).pack(side='right')
                    ttk.Button(btn_frame, text="Cancel",
                               command=rules_win.destroy).pack(
                                   side='right', padx=(0, 4))

                def _show_dict_editor():
                    """Dictionary & Names, from the OCR pane.

                    ⭐ Tony, 2026-10-02: *"I was using the OCR and needed to add
                    a name but couldn't through the OCR, so I opened a different
                    subtitle so I could have access to the Dictionary and Names
                    widget... made me realize that I need to have access to that
                    widget in the OCR menu."* He had to open an unrelated
                    subtitle in another window to reach it — the same dead-end
                    shape as the right-click menu on 2026-09-19 and 09-20.

                    ⚠️ on_change rebuilds the cue tree, which re-runs the review
                    scans — so removing a name here un-greys the rows that were
                    relying on it, immediately. Without that the pane would keep
                    showing a judgement the dictionary no longer supports.
                    """
                    try:
                        from modules.dictionary_editor import show_dictionary_editor
                        show_dictionary_editor(app, mon,
                                               on_change=_rebuild_cue_tree)
                    except Exception as e:
                        messagebox.showerror("Dictionary & Names",
                                             f"Could not open:\n{e}", parent=mon)

                ttk.Button(btn_f, text="OCR Rules",
                           command=_show_ocr_rules).pack(
                               side='left')
                ttk.Button(btn_f, text="Dictionary, Names & Acronyms",
                           command=_show_dict_editor).pack(
                               side='left', padx=(6, 0))

                start_time = [_time.monotonic()]
                cue_count = [0]

                # ── Shared queues for thread-safe UI updates ──
                import queue as _queue
                _progress_queue = _queue.Queue()
                _frame_queue = _queue.Queue()

                # ── Callbacks: push to queue (thread-safe) ──
                def _on_frame(frame_idx, total, img_path, text, start_t, end_t):
                    _frame_queue.put((frame_idx, total, img_path, text, start_t, end_t))

                def _on_progress(msg):
                    _progress_queue.put(msg)

                _last_log_msg = ['']  # avoid duplicate log lines

                def _log(msg):
                    """Append a message to the log window."""
                    # (registered into _editor_log just below, so _trace can
                    # reach this window's panel instead of the main one.)
                    if msg == _last_log_msg[0]:
                        return  # skip duplicate consecutive messages
                    _last_log_msg[0] = msg
                    try:
                        log_text.configure(state='normal')
                        log_text.insert('end', msg + '\n')
                        log_text.see('end')
                        log_text.configure(state='disabled')
                    except tk.TclError:
                        pass

                # ⭐ From here on, _trace() writes into THIS window's Log panel
                # rather than the main encoder log. Registered after the def so
                # the name exists; the list is mutated, never rebound, so the
                # enclosing scope sees it without a `nonlocal`.
                # ⚠️ Cleared in _on_mon_destroy AND on_editor_close — this panel
                # belongs to `mon`, which dies independently of the editor.
                def _editor_log_sink(msg):
                    """_trace's route into this window's Log panel.

                    ⚠️ Checks the widget is ALIVE and lets the failure escape.
                    `_log` catches tk.TclError itself and returns quietly, so
                    handing _trace `_log` directly would make a dead panel look
                    like a successful write and the message would vanish with
                    no fallback. _trace needs the exception to fall back to the
                    main log — belt and braces for a destroy hook that gets
                    missed, which has happened in this window before.
                    """
                    if not log_text.winfo_exists():
                        raise RuntimeError("log panel destroyed")
                    _log(msg)

                _editor_log[0] = _editor_log_sink

                # ── Periodic UI poll: drain queues and update widgets ──
                def _poll_ocr_updates():
                    # Drain progress queue
                    while not _progress_queue.empty():
                        try:
                            msg = _progress_queue.get_nowait()
                            status_label.configure(text=msg)
                            _log(msg)
                            import re as _re
                            pct_match = _re.search(r'\((\d+)%\)', msg)
                            if pct_match:
                                progress_var.set(float(pct_match.group(1)))
                            else:
                                frac_match = _re.search(r'(\d+)/(\d+)', msg)
                                if frac_match:
                                    n, t = int(frac_match.group(1)), int(frac_match.group(2))
                                    if t > 0:
                                        progress_var.set((n / t) * 100)
                        except _queue.Empty:
                            break

                    # Drain frame queue
                    while not _frame_queue.empty():
                        try:
                            (frame_idx, total, img_path, text,
                             start_t, end_t) = _frame_queue.get_nowait()

                            pct = ((frame_idx + 1) / total) * 100 if total > 0 else 0
                            progress_var.set(pct)
                            status_label.configure(
                                text=f"Frame {frame_idx + 1} / {total}")

                            elapsed = _time.monotonic() - start_time[0]
                            if frame_idx > 0:
                                per_frame = elapsed / (frame_idx + 1)
                                remaining = per_frame * (total - frame_idx - 1)
                                eta_m, eta_s = divmod(int(remaining), 60)
                                elapsed_m, elapsed_s = divmod(int(elapsed), 60)
                                stats_label.configure(
                                    text=f"Elapsed: {elapsed_m}m {elapsed_s}s  |  "
                                         f"ETA: {eta_m}m {eta_s}s  |  "
                                         f"Cues found: {cue_count[0]}")

                            if _has_pil and img_path and os.path.exists(img_path):
                                try:
                                    pil_img = Image.open(img_path)
                                    pil_img.thumbnail((320, 80), Image.LANCZOS)
                                    photo = ImageTk.PhotoImage(pil_img)
                                    img_label.configure(image=photo, text='')
                                    img_label._photo = photo
                                except Exception:
                                    img_label.configure(image='', text='[error]')
                            else:
                                img_label.configure(image='', text='[no image]')

                            _set_ocr_text(text if text else '')
                            time_label.configure(text=f"{start_t} → {end_t}")

                            # Filter ghost/noise from the cue list display.
                            if text and not text.startswith('['):
                                cue_count[0] += 1
                                # Replace newlines with ⏎ for single-line display
                                display_text = text.replace('\n', ' ⏎ ')
                                item = cue_tree.insert('', 'end', values=(
                                    cue_count[0], f"{start_t} → {end_t}",
                                    display_text, ''))
                                # Remember which bitmap this row came from, so
                                # selecting it later can show the image the text
                                # was read from. The association is free here —
                                # img_path is already in hand.
                                _row_bitmap[item] = (img_path, text,
                                                     start_t, end_t)
                                children = cue_tree.get_children()
                                if children:
                                    cue_tree.see(children[-1])
                        except _queue.Empty:
                            break

                    # Reschedule if monitor window still exists
                    try:
                        if mon.winfo_exists():
                            mon.after(200, _poll_ocr_updates)
                    except tk.TclError:
                        pass

                # Start the UI polling loop
                mon.after(200, _poll_ocr_updates)

                # ── OCR thread ──
                def _ocr_thread():
                    # Use current cancel_event (may be reassigned on retry)
                    _cancel = cancel_event
                    _ocr_running[0] = True
                    # for_review=True keeps the rendered bitmaps alive and
                    # attaches 'img' to each cue, so a finished run stays
                    # reviewable — click a cue, see the image it was read from.
                    # ⚠️ It also includes empty-OCR cues; everything that writes
                    # or counts these cues must go through write_srt_file /
                    # _real_cue_count. The bitmap dir is OURS to delete now —
                    # see _release_bitmaps().
                    try:
                        ocr_cues = ocr_bitmap_subtitle(
                            video_path, stream_index, ocr_lang,
                            progress_callback=_on_progress,
                            frame_callback=_on_frame,
                            cancel_event=_cancel,
                            for_review=True)
                    except Exception:
                        _ocr_running[0] = False
                        raise
                    ocr_result[0] = ocr_cues

                    def _finish():
                        _ocr_running[0] = False
                        elapsed = _time.monotonic() - start_time[0]
                        elapsed_m, elapsed_s = divmod(int(elapsed), 60)

                        if cancel_event.is_set():
                            # ⚠️ Count only cues with text. for_review=True means
                            # ocr_cues also holds empty-OCR frames, and reporting
                            # those as "cues completed" would overstate the result.
                            cue_n = _real_cue_count(ocr_cues)
                            status_label.configure(
                                text=f"OCR cancelled — {cue_n} cues completed")
                            cancel_btn.configure(text="Close", command=_close_monitor)
                            ttk.Button(btn_f, text="Retry",
                                       command=_do_retry).pack(
                                           side='right', padx=(0, 8))

                            # Save partial results if any cues were completed.
                            # ⚠️ Same reason as the completion path below: goes
                            # through write_srt_file so empty-OCR review cues
                            # never reach a real .srt.
                            if ocr_cues:
                                write_srt_file(ocr_cues, tmp_srt.name)

                                def _save_partial():
                                    _flush_cues_to_tmp()
                                    video_dir = os.path.dirname(video_path)
                                    video_stem = Path(video_path).stem
                                    default_name = f"{video_stem}.{ocr_lang}.partial.srt"
                                    save_path = ask_save_file(
                                        parent=mon, title="Save Partial OCR",
                                        initialdir=video_dir,
                                        initialfile=default_name,
                                        filetypes=[('SRT Subtitle', '*.srt'),
                                                   ('All files', '*.*')])
                                    if save_path:
                                        try:
                                            import shutil
                                            shutil.copy2(tmp_srt.name, save_path)
                                            # ⚠️ The CANCELLED branch has its own
                                            # save/load pair. Marking only the
                                            # completed-run pair would nag him
                                            # after he had already saved a
                                            # partial run — the fifth call site
                                            # the bitmap-leak note warned about.
                                            _ocr_kept['saved'] = True
                                            status_label.configure(
                                                text=f"Saved {cue_n} cues: "
                                                     f"{os.path.basename(save_path)}")
                                        except Exception as e:
                                            messagebox.showerror("Save Error",
                                                f"Failed to save:\n{e}", parent=mon)

                                def _load_partial():
                                    _flush_cues_to_tmp()
                                    _ocr_kept['loaded'] = True
                                    mon.destroy()
                                    with open(tmp_srt.name, 'r', encoding='utf-8',
                                              errors='replace') as f:
                                        srt_data = f.read()
                                    title_str = (
                                        f"Docflix Subtitle Editor — "
                                        f"OCR Stream #{stream_index} "
                                        f"({lang_display}) [partial] — "
                                        f"{os.path.basename(video_path)}")
                                    if _load_cues_into_editor(srt_data, title_str,
                                                              tmp_srt.name):
                                        video_source[0] = {
                                            'path': video_path,
                                            'stream_index': stream_index,
                                            'temp_srt': tmp_srt.name,
                                            'streams': streams,
                                            'stream_info': chosen,
                                            'is_cc': False,
                                            'is_ocr': True,
                                            'ocr_lang': ocr_lang,
                                        }

                                ttk.Button(btn_f, text="Save",
                                           command=_save_partial).pack(
                                               side='right', padx=(0, 8))
                                ttk.Button(btn_f, text="Load into Editor",
                                           command=_load_partial).pack(
                                               side='right', padx=(0, 8))
                            else:
                                try:
                                    os.unlink(tmp_srt.name)
                                except Exception:
                                    pass
                            return

                        if ocr_cues:
                            # ⚠️ Must go through write_srt_file, NOT a hand-rolled
                            # loop. OCR now runs with for_review=True, so ocr_cues
                            # deliberately contains empty-OCR frames (marked
                            # 'empty') for the review pane to flag. write_srt_file
                            # skips textless cues and renumbers contiguously;
                            # writing cue['text'] directly would put blank entries
                            # into a real .srt.
                            write_srt_file(ocr_cues, tmp_srt.name)

                            # ── Automatic blank-frame removal ──
                            # ⭐ Tony, 2026-09-13: "can we remove the empty cues
                            # automatically? I can't see an instance where I
                            # wouldn't want the empty cues removed for editing."
                            # Done — but ONLY the frames that had no ink on
                            # them. An empty cue whose bitmap DID have text is
                            # a line that will silently not exist in the .srt,
                            # and sweeping it out with the blanks would hide
                            # the one failure this pane was built to surface.
                            # See is_blank_frame for how the two are told apart.
                            blanks = drop_empty_cues(ocr_cues)

                            # ── Hand over to the review pane ──
                            # Replace the running commentary with the
                            # reviewable record: each cue linked to its bitmap
                            # and its position in the cue list, flags applied.
                            flagged = _rebuild_cue_tree() or 0
                            lost = sum(1 for c in ocr_cues
                                       if not (c.get('text') or '').strip())
                            bits = []
                            if blanks:
                                bits.append(f"{blanks} blank removed")
                            if lost:
                                bits.append(f"⚠ {lost} OCR MISS")
                            if flagged:
                                bits.append(f"{flagged} to check")
                            flag_txt = ("  |  " + "  |  ".join(bits)) if bits else ""
                            status_label.configure(
                                text=f"Done — {_real_cue_count(ocr_cues)} cues in "
                                     f"{elapsed_m}m {elapsed_s}s{flag_txt}")
                            progress_var.set(100)
                            cancel_btn.configure(text="Close", command=_close_monitor)
                            # Editing happens inline in the cue list now, so
                            # the side box stays a read-only view of the
                            # selected cue beside its bitmap.
                            # ⚠️ Delete is a keystroke with no button, so it has
                            # to be named here or it does not exist as far as
                            # anyone using the pane is concerned.
                            hint_label.configure(
                                text="Double-click a cue's text to edit · "
                                     "click another cue to commit · Esc cancels"
                                     " · Del removes the selected cue (Undo "
                                     "restores)")
                            remove_empty_btn.configure(state='normal')
                            apply_filters_btn.configure(state='normal')

                            def _load_into_editor():
                                _flush_cues_to_tmp()
                                # ⚠️ Set BEFORE destroy. This path calls
                                # mon.destroy() directly rather than
                                # _close_monitor(), so it cannot raise the
                                # warning today — but the flag is what stops it
                                # doing so if anyone ever routes it through the
                                # guard, which is exactly the kind of quiet
                                # regression the five-call-sites note warns of.
                                _ocr_kept['loaded'] = True
                                mon.destroy()
                                with open(tmp_srt.name, 'r', encoding='utf-8',
                                          errors='replace') as f:
                                    srt_data = f.read()
                                title_str = (
                                    f"Docflix Subtitle Editor — "
                                    f"OCR Stream #{stream_index} "
                                    f"({lang_display}) — "
                                    f"{os.path.basename(video_path)}")
                                if _load_cues_into_editor(srt_data, title_str,
                                                          tmp_srt.name):
                                    video_source[0] = {
                                        'path': video_path,
                                        'stream_index': stream_index,
                                        'temp_srt': tmp_srt.name,
                                        'streams': streams,
                                        'stream_info': chosen,
                                        'is_cc': False,
                                        'is_ocr': True,
                                        'ocr_lang': ocr_lang,
                                    }
                                    app.add_log(
                                        f"Opened video subtitle: OCR stream "
                                        f"#{stream_index} ({lang_display}) "
                                        f"from {os.path.basename(video_path)} "
                                        f"({len(cues)} entries)", 'INFO')
                                    editor.after(200, lambda:
                                        _load_waveform_for_video(video_path))
                                else:
                                    os.unlink(tmp_srt.name)

                            def _save_srt():
                                """Save OCR'd SRT alongside the video file."""
                                # ⚠️ Must flush the review pane's work into the
                                # temp file first — see _flush_cues_to_tmp.
                                # Without this, Save writes the pre-review OCR
                                # and reports success.
                                _flush_cues_to_tmp()
                                video_dir = os.path.dirname(video_path)
                                video_stem = Path(video_path).stem
                                default_name = f"{video_stem}.{ocr_lang}.srt"
                                save_path = ask_save_file(
                                    parent=mon,
                                    title="Save OCR Subtitle",
                                    initialdir=video_dir,
                                    initialfile=default_name,
                                    filetypes=[
                                        ('SRT Subtitle', '*.srt'),
                                        ('All files', '*.*'),
                                    ])
                                if save_path:
                                    try:
                                        import shutil
                                        shutil.copy2(tmp_srt.name, save_path)
                                        # ⚠️ INSIDE the try and AFTER the copy —
                                        # a failed write must still count as
                                        # unsaved, or the close guard would wave
                                        # through the one case where the work
                                        # really is about to be lost.
                                        _ocr_kept['saved'] = True
                                        status_label.configure(
                                            text=f"Saved: {os.path.basename(save_path)}")
                                        app.add_log(
                                            f"OCR subtitle saved: {save_path}",
                                            'SUCCESS')
                                    except Exception as e:
                                        messagebox.showerror("Save Error",
                                            f"Failed to save:\n{e}",
                                            parent=mon)

                            ttk.Button(btn_f, text="Save",
                                       command=_save_srt).pack(
                                           side='right', padx=(0, 8))
                            ttk.Button(btn_f, text="Load into Editor",
                                       command=_load_into_editor).pack(
                                           side='right', padx=(0, 8))
                        else:
                            status_label.configure(text="OCR produced no output")
                            cancel_btn.configure(text="Close", command=_close_monitor)
                            os.unlink(tmp_srt.name)

                    editor.after(100, _finish)

                t = threading.Thread(target=_ocr_thread, daemon=True)
                t.start()

                # The X does whatever the bottom button says right now: Cancel OCR
                # while it runs, Close (with its "not saved" guard) once it's done.
                # It used to be wired to _do_cancel only, so after the run the X
                # did nothing at all (Tony, 2026-10-22).
                def _on_mon_x():
                    if _ocr_running[0]:
                        _do_cancel()
                    else:
                        _close_monitor()

                mon.protocol('WM_DELETE_WINDOW', _on_mon_x)

                # ── Drop the next file straight onto the OCR window ──
                # ⭐ Tony, 2026-10-07: *"Right now I have to save, close and then
                # drag it into the subtitle editor window to trigger the OCR."*
                # A drop here = Close, then the same as dropping on the editor.
                # ⚠️ Goes THROUGH _close_monitor, so the "not saved" guard still
                # stands between a drop and losing this run.
                # ⚠️ Deferred with after(): destroying the window a drop landed
                # on, from inside its own drop callback, is the shape of the
                # 2026-08-07 vanishing-window bug.
                if HAS_DND:
                    def _on_mon_drop(event):
                        raw = event.data

                        def _go():
                            if _ocr_running[0]:
                                messagebox.showinfo(
                                    "OCR still running",
                                    "This OCR is still running.\n\n"
                                    "Let it finish (or Cancel OCR), then drop "
                                    "the next file again.",
                                    parent=mon)
                                return
                            _close_monitor()
                            try:
                                still_open = mon.winfo_exists()
                            except tk.TclError:
                                still_open = False
                            if not still_open:
                                on_drop_subtitle(SimpleNamespace(data=raw))
                        editor.after(50, _go)

                    mon.drop_target_register(DND_FILES)
                    mon.dnd_bind('<<Drop>>', _on_mon_drop)
                return  # monitor window handles everything asynchronously

            # ── Non-bitmap: progress dialog during extraction ──
            prog_dlg = tk.Toplevel(editor)
            prog_dlg.title("Importing Subtitle")
            prog_dlg.resizable(False, False)
            prog_dlg.transient(editor)
            prog_dlg.overrideredirect(False)

            prog_f = ttk.Frame(prog_dlg, padding=20)
            prog_f.pack(fill='both', expand=True)
            prog_status = ttk.Label(prog_f,
                      text=f"{extract_label}\n"
                           f"from {os.path.basename(video_path)}...",
                      wraplength=350)
            prog_status.pack(pady=(0, 10))
            prog_var = tk.DoubleVar(value=0)
            prog_bar = ttk.Progressbar(prog_f, mode='determinate',
                                       variable=prog_var,
                                       maximum=100, length=300)
            prog_bar.pack(pady=(0, 5))

            cancel_flag = [False]
            proc_ref = [None]

            def _on_cancel_extract():
                cancel_flag[0] = True
                if proc_ref[0]:
                    try:
                        proc_ref[0].kill()
                    except Exception:
                        pass

            cancel_btn = ttk.Button(prog_f, text="Cancel",
                                    command=_on_cancel_extract)
            cancel_btn.pack(pady=(5, 0))

            app._center_on_main(prog_dlg)
            prog_dlg.grab_set()
            prog_dlg.protocol('WM_DELETE_WINDOW', _on_cancel_extract)

            extract_result = [None]  # (returncode, stderr) or Exception

            def _run_extract():
                try:
                    if is_cc:
                        # Delegate to the shared, verified CC engine
                        # (gpu.extract_closed_captions_to_srt): a 3-tier
                        # ccextractor → ffmpeg-pipe → lavfi[subcc] cascade,
                        # every tier timeout-guarded. This block used to
                        # re-implement those tiers inline and had drifted —
                        # notably a Tier-1 `proc.wait()` with NO timeout that
                        # could hang the whole extraction if ccextractor wedged
                        # on a file. One source of truth now; no hang.
                        from .utils import get_video_duration
                        dur = get_video_duration(video_path)
                        t_out = (max(120, int(dur * 0.5) + 60)
                                 if dur else 600)
                        try:
                            ok = extract_closed_captions_to_srt(
                                video_path, tmp_srt.name, cc_type, t_out)
                        except Exception:
                            ok = False

                        if cancel_flag[0]:
                            extract_result[0] = ('ok', 1, 'Cancelled')
                        elif ok:
                            extract_result[0] = ('ok', 0, '')
                        else:
                            extract_result[0] = ('ok', 1,
                                'CC extraction produced no output — '
                                'the file may not contain readable '
                                'captions.')
                    else:
                        cmd = ['ffmpeg', '-y', '-i', video_path,
                               '-map', f'0:{stream_index}',
                               '-c:s', 'srt', tmp_srt.name]
                        proc = subprocess.Popen(
                            cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True)
                        proc_ref[0] = proc
                        _, stderr = proc.communicate(timeout=60)
                        if cancel_flag[0]:
                            extract_result[0] = ('ok', 1, 'Cancelled')
                        else:
                            extract_result[0] = ('ok', proc.returncode,
                                                 stderr or '')
                except Exception as e:
                    extract_result[0] = ('error', e)

            t = threading.Thread(target=_run_extract, daemon=True)
            t.start()

            def _check_extract():
                if t.is_alive():
                    editor.after(50, _check_extract)
                    return
                prog_bar.stop()
                prog_dlg.grab_release()
                prog_dlg.destroy()

                res = extract_result[0]
                if res is None:
                    os.unlink(tmp_srt.name)
                    return
                if res[0] == 'error':
                    messagebox.showerror("Error",
                        f"Extract error:\n{res[1]}", parent=editor)
                    os.unlink(tmp_srt.name)
                    return
                _, returncode, stderr = res
                if returncode != 0:
                    src_label = ("closed captions" if is_cc
                                 else f"subtitle stream #{stream_index}")
                    messagebox.showerror("Error",
                        f"Failed to extract {src_label}:\n"
                        f"{stderr[-300:]}",
                        parent=editor)
                    os.unlink(tmp_srt.name)
                    return

                with open(tmp_srt.name, 'r', encoding='utf-8',
                          errors='replace') as f:
                    srt_text = f.read()

                # Build title
                lang = chosen['language'] if chosen['language'] != 'und' else '?'
                if is_cc:
                    title_str = (f"Docflix Subtitle Editor — Closed Captions ({lang}) — "
                                 f"{os.path.basename(video_path)}")
                else:
                    title_str = (f"Docflix Subtitle Editor — Stream #{stream_index} ({lang}) — "
                                 f"{os.path.basename(video_path)}")

                if _load_cues_into_editor(srt_text, title_str, tmp_srt.name):
                    # Store video source info for re-muxing on save
                    video_source[0] = {
                        'path': video_path,
                        'stream_index': stream_index,
                        'temp_srt': tmp_srt.name,
                        'streams': streams,
                        'stream_info': chosen,
                        'is_cc': is_cc,
                    }
                    src_label = ("closed captions" if is_cc
                                 else f"stream #{stream_index}")
                    app.add_log(
                        f"Opened video subtitle: {src_label} ({lang}) "
                        f"from {os.path.basename(video_path)} "
                        f"({len(cues)} entries)", 'INFO')
                    # Auto-load waveform timeline
                    editor.after(200, lambda: _load_waveform_for_video(video_path))
                else:
                    os.unlink(tmp_srt.name)

            editor.after(50, _check_extract)

        def _open_dir():
            """Where File → Open starts: the folder of what's open now, else the
            last folder opened from (remembered across sessions). Without one,
            zenity starts in "Recent" (Tony, 12-03)."""
            tmp = tempfile.gettempdir()
            for p in (video_source[0], current_path[0]):
                if p and not str(p).startswith(tmp):
                    d = os.path.dirname(os.path.abspath(str(p)))
                    if os.path.isdir(d):
                        return d
            d = (load_module_prefs('subtitle_editor') or {}).get('last_open_dir')
            return d if d and os.path.isdir(d) else None

        def _remember_dir(path):
            # ⚠️ save_module_prefs writes BOTH stores (see the OCR prompt above).
            try:
                _se = load_module_prefs('subtitle_editor') or {}
                _se['last_open_dir'] = os.path.dirname(os.path.abspath(path))
                save_module_prefs('subtitle_editor', _se)
            except Exception:
                pass

        def do_open_file():
            path = ask_open_file(
                parent=editor,
                initialdir=_open_dir(),
                title="Open Subtitle or Video File",
                filetypes=[
                    ('Subtitle files', '*.srt *.ass *.ssa *.vtt *.sub *.idx'),
                    ('Video files', '*.mkv *.mp4 *.avi *.mov *.wmv *.flv *.webm *.ts *.m2ts *.mts'),
                    ('All files', '*.*'),
                ]
            )
            if not path:
                return
            if not _ok_to_replace_work("opening another file"):
                return
            _remember_dir(path)
            ext = Path(path).suffix.lower()
            if ext in VIDEO_EXTENSIONS or ext == '.idx':
                load_video_subtitle(path)
            else:
                video_source[0] = None  # clear video mode
                load_file(path)

        def on_drop_subtitle(event):
            """Handle subtitle or video files dragged and dropped onto the editor."""
            raw = event.data
            # tkinterdnd2 wraps paths with spaces in curly braces: {/path/to/my file.srt}
            # On Linux, file managers may also send file:// URIs (one per line)
            paths = []
            if 'file://' in raw:
                from urllib.parse import unquote, urlparse
                for line in raw.splitlines():
                    line = line.strip()
                    if line.startswith('file://'):
                        decoded = unquote(urlparse(line).path)
                        if decoded:
                            paths.append(decoded)
            else:
                i = 0
                while i < len(raw):
                    if raw[i] == '{':
                        depth = 1
                        end = i + 1
                        while end < len(raw) and depth > 0:
                            if raw[end] == '{':
                                depth += 1
                            elif raw[end] == '}':
                                depth -= 1
                            end += 1
                        paths.append(raw[i + 1:end - 1])
                        i = end + 1 if end < len(raw) else end
                    elif raw[i] == ' ':
                        i += 1
                    else:
                        end = raw.find(' ', i)
                        if end == -1:
                            paths.append(raw[i:])
                            break
                        else:
                            paths.append(raw[i:end])
                            i = end + 1
            if paths:
                path = paths[0]
                # If a folder was dropped, look for a video file inside
                if os.path.isdir(path):
                    video_files = [
                        os.path.join(path, f) for f in sorted(os.listdir(path))
                        if Path(f).suffix.lower() in VIDEO_EXTENSIONS
                    ]
                    if video_files:
                        path = video_files[0]  # use first video found
                    else:
                        # Try subtitle files
                        sub_files = [
                            os.path.join(path, f) for f in sorted(os.listdir(path))
                            if Path(f).suffix.lower() in SUBTITLE_EXTENSIONS
                        ]
                        if sub_files:
                            path = sub_files[0]
                        else:
                            return  # no supported files in folder

                ext = Path(path).suffix.lower()
                # ⚠️ LOG BEFORE ACTING, not after. The 2026-08-07 bug takes the
                # window down during the drop, so anything logged afterwards
                # never gets written. This line is the last known good state.
                _last_drop[0] = path
                _trace(f"drop -> {path!r} (ext={ext}, branch="
                       f"{'video' if (ext in VIDEO_EXTENSIONS or ext == '.idx') else 'subtitle'})")

                def _load_dropped():
                    if not _ok_to_replace_work("opening another file"):
                        return
                    if ext in VIDEO_EXTENSIONS or ext == '.idx':
                        load_video_subtitle(path)
                    else:
                        video_source[0] = None  # clear video mode
                        load_file(path)

                # ⚠️ Tony, 2026-10-30: dragging a second file in threw away the
                # unsaved edits with no warning; only closing the window asked.
                # ⚠️ Deferred when a question is coming: a modal dialog inside
                # the drop callback would leave the file manager waiting on an
                # unfinished drag, the same shape as the 2026-08-07 bug.
                if cues and _has_unsaved_changes():
                    editor.after(50, _load_dropped)
                else:
                    _load_dropped()

        # ── Register drag-and-drop on the editor window ──
        if HAS_DND:
            editor.drop_target_register(DND_FILES)
            editor.dnd_bind('<<Drop>>', on_drop_subtitle)

        def do_save_file():
            if not cues or not current_path[0]:
                return
            removed = len(original_cues) - len(cues)

            if video_source[0] and video_source[0].get('is_cc'):
                # ── CC source: save as SRT alongside the video ──
                vs = video_source[0]
                video_path = vs['path']
                srt_path = str(Path(video_path).with_suffix('.srt'))
                srt_text = write_srt(cues)
                with open(srt_path, 'w', encoding='utf-8') as f:
                    f.write(srt_text)
                app.add_log(
                    f"Closed captions saved as SRT: {len(cues)} entries "
                    f"({removed} removed) → {os.path.basename(srt_path)}",
                    'SUCCESS')
                original_cues[:] = [dict(c) for c in cues]
                current_path[0] = srt_path
                video_source[0] = None
                _flash_saved(f"✓ Saved — {len(cues)} entries → {os.path.basename(srt_path)}")

            elif video_source[0] and video_source[0].get('is_ocr'):
                # ── OCR source: save as SRT file (bitmap can't be re-muxed as text) ──
                vs = video_source[0]
                video_path = vs['path']
                ocr_lang = vs.get('ocr_lang', 'eng')
                video_stem = Path(video_path).stem
                default_name = f"{video_stem}.{ocr_lang}.srt"
                out_dir = str(Path(video_path).parent)
                out_path = ask_save_file(
                    parent=editor,
                    initialdir=out_dir,
                    initialfile=default_name,
                    defaultextension='.srt',
                    filetypes=[('SubRip', '*.srt'), ('All files', '*.*')]
                )
                if not out_path:
                    return
                with open(out_path, 'w', encoding='utf-8') as f:
                    f.write(write_srt(cues))
                app.add_log(
                    f"OCR subtitle saved: {len(cues)} entries "
                    f"({removed} removed) → {os.path.basename(out_path)}",
                    'SUCCESS')
                original_cues[:] = [dict(c) for c in cues]
                current_path[0] = out_path
                video_source[0] = None
                editor.title(
                    f"Docflix Subtitle Editor — {os.path.basename(out_path)}")
                _flash_saved(
                    f"✓ Saved — {len(cues)} entries → "
                    f"{os.path.basename(out_path)}")

            elif video_source[0]:
                # ── Re-mux edited subtitle back into the video ──
                vs = video_source[0]
                video_path = vs['path']
                stream_idx = vs['stream_index']
                temp_srt = vs['temp_srt']
                streams = vs['streams']

                # Write edited SRT to temp file
                with open(temp_srt, 'w', encoding='utf-8') as f:
                    f.write(write_srt(cues))

                # Build ffmpeg command: map every stream in order, replacing
                # the target subtitle with the edited version to preserve track order
                tmp_out = str(Path(video_path).with_suffix('.tmp' + Path(video_path).suffix))
                cmd = ['ffmpeg', '-y', '-i', video_path, '-i', temp_srt]

                all_streams = get_all_streams(video_path)
                out_sub_count = 0
                replaced_out_sub_idx = None
                for s in all_streams:
                    if s['index'] == stream_idx:
                        # Replace this subtitle with the edited version
                        cmd.extend(['-map', '1:0'])
                        replaced_out_sub_idx = out_sub_count
                        out_sub_count += 1
                    else:
                        cmd.extend(['-map', f"0:{s['index']}"])
                        if s['codec_type'] == 'subtitle':
                            out_sub_count += 1

                # Copy all codecs (no re-encoding)
                cmd.extend(['-c', 'copy'])

                # Preserve metadata on the replaced subtitle stream
                orig = vs['stream_info']
                if replaced_out_sub_idx is not None:
                    if orig.get('language') and orig['language'] != 'und':
                        cmd.extend([f'-metadata:s:s:{replaced_out_sub_idx}',
                                    f"language={orig['language']}"])
                    if orig.get('title'):
                        cmd.extend([f'-metadata:s:s:{replaced_out_sub_idx}',
                                    f"title={orig['title']}"])
                    # Preserve disposition flags
                    disp_parts = []
                    if orig.get('default'):
                        disp_parts.append('default')
                    if orig.get('forced'):
                        disp_parts.append('forced')
                    if orig.get('sdh'):
                        disp_parts.append('hearing_impaired')
                    if disp_parts:
                        cmd.extend([f'-disposition:s:{replaced_out_sub_idx}',
                                    '+'.join(disp_parts)])

                    # For MP4 containers, subtitle codec must be mov_text
                    if Path(video_path).suffix.lower() in ('.mp4', '.m4v'):
                        cmd.extend([f'-c:s:{replaced_out_sub_idx}', 'mov_text'])

                cmd.append(tmp_out)

                app.add_log(f"Re-muxing subtitle into {os.path.basename(video_path)}...",
                             'INFO')
                app.add_log(f"ffmpeg command: {' '.join(cmd)}", 'INFO')
                editor.update_idletasks()

                try:
                    result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
                    if result.returncode != 0:
                        app.add_log(f"Re-mux stderr: {result.stderr[-500:]}", 'ERROR')
                        messagebox.showerror("Re-mux Failed",
                            f"Failed to save subtitle back to video:\n\n"
                            f"{result.stderr[-400:]}",
                            parent=editor)
                        # Clean up failed temp output
                        if os.path.exists(tmp_out):
                            os.unlink(tmp_out)
                        return

                    # Atomic replace: swap temp output over original
                    os.replace(tmp_out, video_path)

                    # Cleanup temp SRT
                    try:
                        os.unlink(temp_srt)
                    except OSError:
                        pass

                    app.add_log(f"Subtitle re-muxed into video: {len(cues)} entries "
                                 f"({removed} removed) → {os.path.basename(video_path)}",
                                 'SUCCESS')
                    # Reset baseline so unsaved-changes check is accurate
                    original_cues[:] = [dict(c) for c in cues]
                    messagebox.showinfo("Saved",
                        f"Subtitle stream #{stream_idx} saved back to:\n"
                        f"{os.path.basename(video_path)}",
                        parent=editor)
                    # ⚠️ Stay in video mode. Clearing it here left current_path on
                    # the temp extract (/tmp/tmpXXXX.srt), which the remux has just
                    # deleted: Export then opened in /tmp offering "tmpXXXX.srt",
                    # and a SECOND Ctrl+S wrote the fix to /tmp with a green
                    # "Saved" flash, never reaching the video (Tony, 2026-10-22).
                    # Re-muxing again is safe: track order is preserved, so the
                    # stream index still points at this subtitle.

                except Exception as e:
                    messagebox.showerror("Error", f"Re-mux error:\n{e}", parent=editor)
                    if os.path.exists(tmp_out):
                        os.unlink(tmp_out)
            else:
                # ── Normal subtitle file save ──
                with open(current_path[0], 'w', encoding='utf-8') as f:
                    f.write(write_srt(cues))
                app.add_log(f"Subtitle saved: {len(cues)} entries ({removed} removed) → "
                             f"{os.path.basename(current_path[0])}", 'SUCCESS')
                # Reset baseline so unsaved-changes check is accurate
                original_cues[:] = [dict(c) for c in cues]
                _flash_saved(f"✓ Saved — {len(cues)} entries")

        def _srt_save_target():
            """(folder, filename) to offer when saving the subtitle out as an .srt.

            From a video, it goes next to the video, named after it, with the
            language of the stream being edited: "Show - S06E07 - Title.eng.srt".
            That used to be OCR-only; a text stream exported as "Title.srt"
            (Tony, 2026-10-22). 'und' or missing → eng, his library's default.
            """
            vs = video_source[0]
            if vs:
                ref_path = vs['path']
                if vs.get('is_ocr'):
                    lang = vs.get('ocr_lang')
                else:
                    lang = (vs.get('stream_info') or {}).get('language')
                if not lang or lang == 'und':
                    lang = 'eng'
                return (str(Path(ref_path).parent),
                        f"{Path(ref_path).stem}.{lang}.srt")
            if current_path[0]:
                ref_path = current_path[0]
                return str(Path(ref_path).parent), f"{Path(ref_path).stem}.srt"
            return '', "subtitle.srt"

        def do_save_as():
            if not cues:
                return
            out_dir, default_name = _srt_save_target()
            out_path = ask_save_file(
                parent=editor,
                initialdir=out_dir,
                initialfile=default_name,
                defaultextension='.srt',
                filetypes=[('SubRip', '*.srt'), ('All files', '*.*')]
            )
            if not out_path:
                return
            with open(out_path, 'w', encoding='utf-8') as f:
                f.write(write_srt(cues))
            # ⚠️ Without this, the unsaved-changes prompt still fired after a
            # successful Save As.
            original_cues[:] = [dict(c) for c in cues]
            current_path[0] = out_path
            editor.title(f"Docflix Subtitle Editor — {os.path.basename(out_path)}")
            app.add_log(f"Subtitle saved as: {out_path}", 'SUCCESS')
            _flash_saved(f"✓ Saved as — {os.path.basename(out_path)}")

        def do_export():
            if not cues:
                messagebox.showwarning("Empty", "No subtitle entries to export.",
                                       parent=editor)
                return
            # Use the video file path for directory/name when editing a video subtitle
            out_dir, default_name = _srt_save_target()
            out_path = ask_save_file(
                parent=editor,
                initialdir=out_dir,
                initialfile=default_name,
                defaultextension='.srt',
                filetypes=[('SubRip', '*.srt'), ('All files', '*.*')]
            )
            if not out_path:
                return
            with open(out_path, 'w', encoding='utf-8') as f:
                f.write(write_srt(cues))
            app.add_log(f"Exported subtitle → {out_path}", 'SUCCESS')

        file_menu.add_command(label="Open...", accelerator="Ctrl+O", command=do_open_file)
        file_menu.add_separator()
        file_menu.add_command(label="Save", accelerator="Ctrl+S", command=do_save_file)
        file_menu.add_command(label="Save As...", accelerator="Ctrl+Shift+S",
                              command=do_save_as)
        file_menu.add_command(label="Export SRT...", command=do_export)
        file_menu.add_separator()
        file_menu.add_command(label="Batch Filter...", command=app.open_batch_filter)
        file_menu.add_separator()
        file_menu.add_command(label="Close", command=lambda: on_editor_close())

        editor.bind('<Control-o>', lambda e: do_open_file())
        editor.bind('<Control-O>', lambda e: do_open_file())
        editor.bind('<Control-s>', lambda e: do_save_file())
        editor.bind('<Control-S>', lambda e: do_save_file())

        # ── Filters menu ──
        def apply_filter(filter_func, name):
            nonlocal cues
            push_undo()
            before = len(cues)
            cues = filter_func(cues)
            after = len(cues)
            app.add_log(f"Filter '{name}': {before - after} entries removed, "
                         f"{after} remaining", 'INFO')
            refresh_tree(cues)

        def _is_mostly_allcaps():
            """Check if the subtitle text is mostly ALL CAPS."""
            if not cues:
                return False
            all_text = ' '.join(c['text'] for c in cues)
            alpha = re.sub(r'[^a-zA-Z]', '', all_text)
            if not alpha:
                return False
            return sum(1 for c in alpha if c.isupper()) / len(alpha) >= 0.6

        def apply_remove_hi():
            """Apply Remove HI, auto-running Fix ALL CAPS first if text is all-caps."""
            nonlocal cues
            if _is_mostly_allcaps():
                app.add_log("Text is mostly ALL CAPS — running Fix ALL CAPS first "
                             "to avoid false HI detection", 'INFO')
                push_undo()
                cues = filter_fix_caps(cues,
                                      app.custom_cap_words + temp_cap_words,
                                      use_names_db=getattr(
                                          app, 'use_names_db', False))
                refresh_tree(cues)
            apply_filter(filter_remove_hi, "Remove HI")

        def undo_all():
            nonlocal cues
            push_undo()
            cues = [dict(c) for c in original_cues]
            refresh_tree(cues)
            app.add_log("Subtitle edits reset to original", 'INFO')

        filter_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Tools", menu=filter_menu)
        filter_menu.add_command(label="Remove HI  [brackets] (parens) Speaker:",
                                command=lambda: apply_remove_hi())
        filter_menu.add_command(label="Remove Tags  <i> {\\an8}",
                                command=lambda: apply_filter(filter_remove_tags, "Remove Tags"))

        def apply_remove_ads():
            apply_filter(lambda c: filter_remove_ads(c, app.custom_ad_patterns),
                         "Remove Ads")

        filter_menu.add_command(label="Remove Ads / Credits", command=apply_remove_ads)
        filter_menu.add_command(label="Remove Stray Notes  ♪ ♫",
                                command=lambda: apply_filter(filter_remove_music_notes, "Remove Stray Notes"))

        def _show_fix_music_notes_preview():
            """Show preview of OCR music note fixes before applying."""
            from .subtitle_filters import fix_music_note_text
            nonlocal cues

            # Find cues where fix_music_note_text changes the text
            fixes = []
            for i, cue in enumerate(cues):
                fixed = fix_music_note_text(cue['text'])
                if fixed != cue['text']:
                    fixes.append((i, cue, fixed))

            if not fixes:
                messagebox.showinfo("No Matches",
                    "No music note OCR misreads found.", parent=editor)
                return

            pw = tk.Toplevel(editor)
            pw.title(f"Fix Music Notes — {len(fixes)} cues matched")
            pw.geometry(scaled_geometry(pw, 750, 500))
            pw.minsize(400, 300)

            ttk.Label(pw, text="Uncheck cues you want to skip:",
                      font=('Helvetica', 10, 'bold')).pack(anchor='w', padx=10, pady=(10, 4))

            def _select_all():
                for _, var, _ in check_vars:
                    var.set(True)
            def _select_none():
                for _, var, _ in check_vars:
                    var.set(False)

            def _apply():
                nonlocal cues
                push_undo()
                apply_indices = {idx: fixed for idx, var, fixed
                                 in check_vars if var.get()}
                if not apply_indices:
                    pw.destroy()
                    return
                new_cues = []
                for i, cue in enumerate(cues):
                    if i in apply_indices:
                        new_cues.append({**cue, 'text': apply_indices[i]})
                    else:
                        new_cues.append(cue)
                cues = new_cues
                app.add_log(f"Filter 'Fix Music Notes': {len(apply_indices)} "
                             f"cues fixed", 'INFO')
                refresh_tree(cues)
                pw.destroy()

            # Buttons — single row matching ALL CAPS HI layout
            btn_frame = ttk.Frame(pw)
            btn_frame.pack(side='bottom', fill='x', padx=10, pady=(4, 10))
            ttk.Button(btn_frame, text="Select All", command=_select_all).pack(side='left', padx=(0, 4))
            ttk.Button(btn_frame, text="Select None", command=_select_none).pack(side='left')
            ttk.Label(btn_frame, text=f"{len(fixes)} cues matched",
                      foreground='gray').pack(side='left', padx=(10, 0))
            ttk.Button(btn_frame, text="Cancel", command=pw.destroy).pack(side='right', padx=(4, 0))
            ttk.Button(btn_frame, text="Apply", command=_apply).pack(side='right')

            # Scrollable checkbox list — fills remaining space
            canvas = tk.Canvas(pw)
            v_scroll = ttk.Scrollbar(pw, orient='vertical', command=canvas.yview)
            scroll_frame = ttk.Frame(canvas)
            scroll_frame.bind('<Configure>',
                lambda e: canvas.configure(scrollregion=canvas.bbox('all')))
            canvas.create_window((0, 0), window=scroll_frame, anchor='nw')
            canvas.configure(yscrollcommand=v_scroll.set)
            v_scroll.pack(side='right', fill='y', pady=4)
            canvas.pack(side='left', fill='both', expand=True, padx=(10, 0), pady=4)

            def _on_mousewheel(event):
                canvas.yview_scroll(-1 * (event.delta // 120 or (
                    -1 if event.num == 4 else 1)), 'units')
            canvas.bind('<MouseWheel>', _on_mousewheel)
            canvas.bind('<Button-4>', _on_mousewheel)
            canvas.bind('<Button-5>', _on_mousewheel)

            check_vars = []
            for idx, cue, fixed in fixes:
                var = tk.BooleanVar(value=True)
                check_vars.append((idx, var, fixed))
                frame = ttk.Frame(scroll_frame)
                frame.pack(fill='x', padx=4, pady=2)
                ttk.Checkbutton(frame, variable=var).pack(side='left')
                time_str = f"{cue['start']} → {cue['end']}"
                before_text = cue['text'].replace('\n', ' │ ')
                after_text = fixed.replace('\n', ' │ ')
                ttk.Label(frame,
                          text=f"#{idx+1}  {time_str}\n"
                               f"  Before: {before_text}\n"
                               f"  After:   {after_text}",
                          wraplength=630, justify='left').pack(side='left', padx=(4, 0))

        filter_menu.add_command(label="Fix Music Notes  ♪ (OCR)",
                                command=_show_fix_music_notes_preview)
        filter_menu.add_command(label="Fix OCR Errors  '' | 0",
                                command=lambda: apply_filter(filter_fix_ocr, "Fix OCR Errors"))
        filter_menu.add_command(label="Remove Leading Dashes  -",
                                command=lambda: apply_filter(filter_remove_leading_dashes, "Remove Leading Dashes"))
        filter_menu.add_command(label="Fix Whitespace  (no-break / padded spaces)",
                                command=lambda: apply_filter(filter_fix_whitespace, "Fix Whitespace"))

        def _show_caps_hi_preview():
            """Show preview window of cues to be removed by ALL CAPS HI filter."""
            from .subtitle_filters import _is_caps_hi_line
            nonlocal cues

            # Find cues that would be fully or partially removed
            removals = []
            for i, cue in enumerate(cues):
                lines = cue['text'].split('\n')
                caps_lines = [line for line in lines if _is_caps_hi_line(line)]
                if caps_lines:
                    removals.append((i, cue, caps_lines))

            if not removals:
                messagebox.showinfo("No Matches",
                    "No ALL CAPS HI cues found to remove.", parent=editor)
                return

            pw = tk.Toplevel(editor)
            pw.withdraw()
            pw.title(f"Remove ALL CAPS HI — {len(removals)} cues matched")
            pw.geometry(scaled_geometry(pw, 750, 500))
            pw.minsize(*scaled_minsize(pw, 650, 300))

            # Buttons packed first (bottom) so they are never clipped
            btn_frame = ttk.Frame(pw)
            btn_frame.pack(side='bottom', fill='x', padx=10, pady=(4, 10))

            ttk.Label(pw, text="Uncheck cues you want to keep:",
                      font=('Helvetica', 10, 'bold')).pack(anchor='w', padx=10, pady=(10, 4))

            # Scrollable checkbox list
            canvas = tk.Canvas(pw)
            v_scroll = ttk.Scrollbar(pw, orient='vertical', command=canvas.yview)
            scroll_frame = ttk.Frame(canvas)
            scroll_frame.bind('<Configure>',
                lambda e: canvas.configure(scrollregion=canvas.bbox('all')))
            canvas.create_window((0, 0), window=scroll_frame, anchor='nw')
            canvas.configure(yscrollcommand=v_scroll.set)
            canvas.pack(side='left', fill='both', expand=True, padx=(10, 0), pady=4)
            v_scroll.pack(side='right', fill='y', pady=4)

            def _on_mousewheel(event):
                canvas.yview_scroll(-1 * (event.delta // 120 or (
                    -1 if event.num == 4 else 1)), 'units')
            canvas.bind('<MouseWheel>', _on_mousewheel)
            canvas.bind('<Button-4>', _on_mousewheel)
            canvas.bind('<Button-5>', _on_mousewheel)

            check_vars = []
            for idx, cue, caps_lines in removals:
                var = tk.BooleanVar(value=True)
                check_vars.append((idx, var))
                frame = ttk.Frame(scroll_frame)
                frame.pack(fill='x', padx=4, pady=2)
                ttk.Checkbutton(frame, variable=var).pack(side='left')
                time_str = f"{cue['start']} → {cue['end']}"
                text_preview = cue['text'].replace('\n', ' │ ')
                ttk.Label(frame, text=f"#{idx+1}  {time_str}  —  {text_preview}",
                          wraplength=620, justify='left').pack(side='left', padx=(4, 0))

            def _select_all():
                for _, var in check_vars:
                    var.set(True)
            def _select_none():
                for _, var in check_vars:
                    var.set(False)

            def _apply():
                nonlocal cues
                push_undo()
                remove_indices = {idx for idx, var in check_vars if var.get()}
                if not remove_indices:
                    pw.destroy()
                    return
                new_cues = []
                for i, cue in enumerate(cues):
                    if i in remove_indices:
                        lines = cue['text'].split('\n')
                        kept_lines = [l for l in lines if not _is_caps_hi_line(l)]
                        text = '\n'.join(kept_lines).strip()
                        text = re.sub(r'^\s*-?\s*$', '', text, flags=re.MULTILINE)
                        text = re.sub(r'\n{2,}', '\n', text).strip()
                        if text:
                            new_cues.append({**cue, 'text': text})
                    else:
                        new_cues.append(cue)
                removed = len(cues) - len(new_cues)
                cues = new_cues
                app.add_log(f"Filter 'Remove CAPS HI': {removed} entries removed, "
                             f"{len(cues)} remaining", 'INFO')
                refresh_tree(cues)
                pw.destroy()

            ttk.Button(btn_frame, text="Select All", command=_select_all).pack(side='left', padx=(0, 4))
            ttk.Button(btn_frame, text="Select None", command=_select_none).pack(side='left')
            ttk.Label(btn_frame, text=f"{len(removals)} cues matched",
                      foreground='gray').pack(side='left', padx=(10, 0))
            ttk.Button(btn_frame, text="Cancel", command=pw.destroy).pack(side='right', padx=(4, 0))
            ttk.Button(btn_frame, text="Apply", command=_apply).pack(side='right')

            # Center on editor and show
            pw.update_idletasks()
            center_window_on_parent(pw, editor)
            pw.deiconify()

        filter_menu.add_command(label="Remove ALL CAPS HI  (UK style)",
                                command=_show_caps_hi_preview)
        filter_menu.add_command(label="Remove Off-Screen Quotes  ' '  (UK style)",
                                command=lambda: apply_filter(filter_remove_offscreen_quotes, "Remove Off-Screen Quotes"))
        filter_menu.add_separator()
        filter_menu.add_command(label="Remove Duplicates",
                                command=lambda: apply_filter(filter_remove_duplicates, "Remove Duplicates"))
        filter_menu.add_command(label="Merge Duplicates",
                                command=lambda: apply_filter(filter_merge_duplicates, "Merge Duplicates"))
        filter_menu.add_command(label="Merge Short Cues",
                                command=lambda: apply_filter(filter_merge_short, "Merge Short Cues"))
        filter_menu.add_command(label="Reduce to 2 Lines",
                                command=lambda: apply_filter(filter_reduce_lines, "Reduce to 2 Lines"))
        filter_menu.add_command(label="Collapse Paint-On CC",
                                command=lambda: apply_filter(filter_collapse_paint_on, "Collapse Paint-On CC"))
        filter_menu.add_separator()

        # ── Fix ALL CAPS ──
        if not hasattr(app, 'custom_cap_words'):
            app.custom_cap_words = []

        def show_fix_caps_dialog():
            cd = tk.Toplevel(editor)
            cd.title("Fix ALL CAPS")
            # 720 not 560: the dialog now carries THREE sections — permanent
            # names, this-file-only names, and the names database. It is
            # resizable, but the default should not open pre-cramped.
            cd.geometry("460x720")
            app._center_on_main(cd)
            cd.resizable(True, True)
            # Keep on top but don't grab — allows scrolling the subtitle list
            cd.attributes('-topmost', True)

            ttk.Label(cd, text="Converts ALL CAPS text to sentence case.\n"
                      "Add character names below to preserve their capitalisation.\n"
                      "You can scroll the subtitle list to find names.",
                      justify='center', padding=(10, 10)).pack()

            # ⚠️ The title NAMES THE OTHER DOOR. This listbox and the "Names"
            # pane in Tools ▸ Dictionary & Names are the SAME
            # app.custom_cap_words list under two different names, and nothing
            # said so. Tony spent an afternoon on 2026-09-30 watching a word he
            # had deleted reappear; removing it in one place and re-adding it
            # from the other is indistinguishable from a broken delete.
            lf = ttk.LabelFrame(cd, text="Custom Names — same list as Tools ▸ Dictionary & Names",
                                padding=8)
            lf.pack(fill='both', expand=True, padx=10, pady=5)

            word_list = tk.Listbox(lf, height=8, font=('Courier', 10))
            word_list.pack(fill='both', expand=True)
            for w in app.custom_cap_words:
                word_list.insert('end', w)

            add_frame = ttk.Frame(lf)
            add_frame.pack(fill='x', pady=(4, 0))
            new_word_var = tk.StringVar()
            word_entry = ttk.Entry(add_frame, textvariable=new_word_var)
            word_entry.pack(side='left', fill='x', expand=True, padx=(0, 4))
            word_entry.focus_set()
            # Right-click context menu for copy/paste
            _wm = tk.Menu(word_entry, tearoff=0)
            _wm.add_command(label="Cut", command=lambda: word_entry.event_generate('<<Cut>>'))
            _wm.add_command(label="Copy", command=lambda: word_entry.event_generate('<<Copy>>'))
            _wm.add_command(label="Paste", command=lambda: word_entry.event_generate('<<Paste>>'))
            _wm.add_separator()
            _wm.add_command(label="Select All",
                command=lambda: (word_entry.select_range(0, 'end'), word_entry.icursor('end')))
            word_entry.bind('<Button-3>', lambda e, m=_wm: m.tk_popup(e.x_root, e.y_root))

            def add_word():
                word = new_word_var.get().strip()
                if not word:
                    return
                if word.lower() not in [w.lower() for w in app.custom_cap_words]:
                    app.custom_cap_words.append(word)
                    word_list.insert('end', word)
                    app.save_preferences()
                new_word_var.set('')

            def remove_word():
                """Remove the SELECTED WORD, not whatever is at that index.

                ⚠️⚠️ WAS `app.custom_cap_words.pop(sel[0])` — deleting by LISTBOX
                POSITION. The listbox is filled ONCE when the dialog opens, and
                this dialog is deliberately non-modal and topmost ("allows
                scrolling the subtitle list"), so `app.custom_cap_words` can be
                mutated underneath it the whole time it is open — by Tools ▸
                Dictionary & Names, by "Add as a name" in the editor tree, by
                the OCR review pane. Any of those shifts every later index by
                one, and Remove then silently deleted a DIFFERENT word than the
                one highlighted. Found 2026-10-01 while chasing a name that kept
                coming back; Tony had no way to see it happen.

                ⚠️ remove() takes the first exact match; add_word() dedupes
                case-insensitively, so there is never more than one.
                """
                sel = word_list.curselection()
                if not sel:
                    return
                word = word_list.get(sel[0])     # ask the WIDGET what is selected
                try:
                    app.custom_cap_words.remove(word)
                except ValueError:
                    pass        # already gone — the list moved under us; the
                                # row still goes, which is what he asked for
                word_list.delete(sel[0])
                app.save_preferences()

            ttk.Button(add_frame, text="Add", command=add_word).pack(side='right')
            word_entry.bind('<Return>', lambda e: add_word())

            ttk.Label(lf, text="Saved automatically. This is the same list as \nTools ▸ Dictionary & Names — editing either changes both.",
                      font=('Helvetica', 8), foreground='gray').pack(anchor='w')

            # ── This-file-only names ────────────────────────────────────────
            # Deliberately sits directly under the permanent list: the two frame
            # titles next to each other are the whole explanation of when to use
            # which, with no help text to read.
            tf = ttk.LabelFrame(cd, text="This File Only (cleared when you open another)",
                                padding=8)
            tf.pack(fill='both', expand=True, padx=10, pady=5)

            temp_list = tk.Listbox(tf, height=5, font=('Courier', 10))
            temp_list.pack(fill='both', expand=True)
            for w in temp_cap_words:
                temp_list.insert('end', w)

            temp_add_frame = ttk.Frame(tf)
            temp_add_frame.pack(fill='x', pady=(4, 0))
            temp_var = tk.StringVar()
            temp_entry = ttk.Entry(temp_add_frame, textvariable=temp_var)
            temp_entry.pack(side='left', fill='x', expand=True, padx=(0, 4))
            temp_entry.bind('<Button-3>',
                            lambda e, m=_wm: m.tk_popup(e.x_root, e.y_root))

            def add_temp():
                word = temp_var.get().strip()
                if not word:
                    return
                existing = [w.lower() for w in temp_cap_words + app.custom_cap_words]
                if word.lower() not in existing:
                    temp_cap_words.append(word)
                    temp_list.insert('end', word)
                temp_var.set('')

            def remove_temp():
                sel = temp_list.curselection()
                if sel:
                    temp_cap_words.pop(sel[0])
                    temp_list.delete(sel[0])

            ttk.Button(temp_add_frame, text="Add",
                       command=add_temp).pack(side='right')
            temp_entry.bind('<Return>', lambda e: add_temp())
            ttk.Button(tf, text="Remove Selected",
                       command=remove_temp).pack(anchor='w', pady=(4, 0))
            ttk.Label(tf,
                      text="For names that are also ordinary words — Grace, Mark, "
                           "Bill, Rose.\nAdding those permanently would capitalise "
                           "the noun too.",
                      font=('Helvetica', 8), foreground='gray',
                      justify='left').pack(anchor='w')

            # ── Names Database section ──
            nf = ttk.LabelFrame(cd, text="Names Database (optional)",
                                padding=8)
            nf.pack(fill='x', padx=10, pady=5)

            db_available = is_names_db_available()
            if db_available and is_names_db_loaded():
                status_text = f"Installed ({get_names_db_count():,} names loaded)"
            elif db_available:
                status_text = "Installed (not active)"
            else:
                status_text = "Not installed"
            status_var = tk.StringVar(value=status_text)
            ttk.Label(nf, textvariable=status_var,
                      font=('Helvetica', 9)).pack(anchor='w')

            use_db_var = tk.BooleanVar(
                value=getattr(app, 'use_names_db', False))

            def on_use_db_toggle():
                if use_db_var.get():
                    if not is_names_db_available():
                        messagebox.showinfo(
                            "Names Database",
                            "Names database not downloaded yet.\n"
                            "Click 'Download Names Database' first.",
                            parent=cd)
                        use_db_var.set(False)
                        return
                    if not is_names_db_loaded():
                        count = load_names_db()
                        status_var.set(
                            f"Installed ({count:,} names loaded)")
                else:
                    unload_names_db()
                    if is_names_db_available():
                        status_var.set("Installed (not active)")
                app.use_names_db = use_db_var.get()
                app.save_preferences()

            ttk.Checkbutton(nf, text="Use Names Database",
                            variable=use_db_var,
                            command=on_use_db_toggle).pack(anchor='w',
                                                           pady=(4, 0))

            def download_names_db():
                import urllib.request
                dl_btn.configure(state='disabled')
                status_var.set("Downloading...")
                cd.update_idletasks()

                def do_download():
                    try:
                        NAMES_DB_DIR.mkdir(parents=True, exist_ok=True)
                        for fname, url in NAMES_DB_URLS.items():
                            req = urllib.request.Request(url, headers={
                                'User-Agent': 'Docflix-Media-Suite/1.0'})
                            with urllib.request.urlopen(
                                    req, timeout=60) as resp:
                                data = resp.read()
                            (NAMES_DB_DIR / fname).write_bytes(data)
                        # Auto-load
                        count = load_names_db()
                        def on_done():
                            status_var.set(
                                f"Installed ({count:,} names loaded)")
                            use_db_var.set(True)
                            app.use_names_db = True
                            app.save_preferences()
                            dl_btn.configure(state='normal')
                        cd.after(0, on_done)
                    except Exception as e:
                        def on_err():
                            status_var.set(f"Download failed: {e}")
                            dl_btn.configure(state='normal')
                        cd.after(0, on_err)

                threading.Thread(target=do_download,
                                 daemon=True).start()

            dl_btn = ttk.Button(nf, text="Download Names Database",
                                command=download_names_db)
            dl_btn.pack(anchor='w', pady=(4, 0))
            ttk.Label(nf,
                      text="Downloads ~14 MB of first + last names "
                           "from GitHub\n(Aptivi/NamesList — open-source).",
                      font=('Helvetica', 8),
                      foreground='gray').pack(anchor='w')

            btn_frame = ttk.Frame(cd, padding=(10, 8, 10, 10))
            btn_frame.pack(fill='x')
            ttk.Button(btn_frame, text="Remove Selected", command=remove_word).pack(side='left')
            ttk.Button(btn_frame, text="Apply",
                       command=lambda: (cd.destroy(), apply_filter(
                           lambda c: filter_fix_caps(
                               # permanent + this-file-only, in that order
                               c, app.custom_cap_words + temp_cap_words,
                               use_names_db=getattr(
                                   app, 'use_names_db', False)),
                           "Fix ALL CAPS"))).pack(side='right')
            ttk.Button(btn_frame, text="Close", command=cd.destroy).pack(side='right', padx=4)

        filter_menu.add_command(label="Fix ALL CAPS...", command=show_fix_caps_dialog)
        filter_menu.add_separator()

        def show_ad_patterns_dialog():
            pd = tk.Toplevel(editor)
            pd.title("Ad / Credit Patterns")
            pd.geometry("500x420")
            pd.transient(editor)
            pd.grab_set()
            app._center_on_main(pd)
            pd.resizable(True, True)

            bf = ttk.LabelFrame(pd, text="Built-in Patterns (always active)", padding=8)
            bf.pack(fill='x', padx=10, pady=(10, 5))
            builtin_list = tk.Listbox(bf, height=6, font=('Courier', 9))
            builtin_list.pack(fill='x')
            for p in BUILTIN_AD_PATTERNS:
                builtin_list.insert('end', p)

            cf = ttk.LabelFrame(pd, text="Custom Patterns (saved to preferences)", padding=8)
            cf.pack(fill='both', expand=True, padx=10, pady=5)

            custom_list = tk.Listbox(cf, height=8, font=('Courier', 9))
            custom_list.pack(fill='both', expand=True)
            for p in app.custom_ad_patterns:
                custom_list.insert('end', p)

            add_frame = ttk.Frame(cf)
            add_frame.pack(fill='x', pady=(4, 0))
            new_pattern_var = tk.StringVar()
            pattern_entry = ttk.Entry(add_frame, textvariable=new_pattern_var)
            pattern_entry.pack(side='left', fill='x', expand=True, padx=(0, 4))

            def add_pattern():
                pat = new_pattern_var.get().strip()
                if not pat:
                    return
                try:
                    re.compile(pat)
                except re.error as e:
                    messagebox.showwarning("Invalid Pattern",
                                           f"Not a valid regex:\n{e}", parent=pd)
                    return
                if pat not in app.custom_ad_patterns:
                    app.custom_ad_patterns.append(pat)
                    custom_list.insert('end', pat)
                    new_pattern_var.set('')
                    app.add_log(f"Added custom ad pattern: {pat}", 'INFO')

            def remove_selected():
                sel = custom_list.curselection()
                if not sel:
                    return
                idx = sel[0]
                removed = app.custom_ad_patterns.pop(idx)
                custom_list.delete(idx)
                app.add_log(f"Removed custom ad pattern: {removed}", 'INFO')

            ttk.Button(add_frame, text="Add", command=add_pattern).pack(side='right')
            pattern_entry.bind('<Return>', lambda e: add_pattern())

            ttk.Label(cf, text="Patterns are case-insensitive regex matched at start of line.",
                      font=('Helvetica', 8), foreground='gray').pack(anchor='w')

            btn_frame = ttk.Frame(pd, padding=(10, 6, 10, 10))
            btn_frame.pack(fill='x')
            ttk.Button(btn_frame, text="Remove Selected", command=remove_selected).pack(side='left')

            def save_and_close():
                app.save_preferences()
                pd.destroy()

            ttk.Button(btn_frame, text="Save & Close", command=save_and_close).pack(side='right')
            ttk.Button(btn_frame, text="Cancel", command=pd.destroy).pack(side='right', padx=4)

        filter_menu.add_command(label="Manage Ad Patterns...",
                                command=show_ad_patterns_dialog)
        filter_menu.add_separator()
        filter_menu.add_command(label="Spell Check...",
                                accelerator="F7",
                                command=lambda: _show_spell_check())

        # ── The two highlight MODES, remembered between files ───────────────
        # ⭐ Tony, 2026-10-01: *"I'd like to make the Find all caps words and
        # highlight spelling errors to be on or off. That way when I load a new
        # subtitle, I don't have to select those two every time."*
        # ⚠️ They were add_command — one-shot actions with no way to turn them
        # OFF except loading another file. As checkbuttons they gain an explicit
        # off AND they persist.
        caps_mode_var = tk.BooleanVar(value=caps_highlight_on[0])
        spell_mode_var = tk.BooleanVar(value=spell_scanned[0])

        def _remember_modes():
            app.sub_caps_highlight = bool(caps_mode_var.get())
            app.sub_spell_highlight = bool(spell_mode_var.get())
            try:
                app.save_preferences()
            except Exception:
                pass        # standalone launch may have no prefs store

        def _toggle_caps_mode():
            if caps_mode_var.get():
                _find_allcaps()
                # ⚠️ Reflect REALITY, not the request: _find_allcaps switches
                # itself off when the file contains no ALL CAPS at all, and a
                # tick next to a mode that is not running would be a small lie.
                caps_mode_var.set(caps_highlight_on[0])
            else:
                caps_highlight_on[0] = False
                refresh_tree(cues)
            _remember_modes()

        def _toggle_spell_mode():
            if spell_mode_var.get():
                _highlight_spelling()
                spell_mode_var.set(spell_scanned[0])
            else:
                spell_scanned[0] = False
                # ⚠️ Clear the detail maps with the flag. A stale {index: words}
                # would feed the Note column words from a scan no longer on.
                spell_error_indices.clear()
                spell_error_words.clear()
                spell_name_fixes.clear()
                refresh_tree(cues)
            _remember_modes()

        filter_menu.add_checkbutton(label="Highlight Spelling Errors",
                                    variable=spell_mode_var,
                                    command=_toggle_spell_mode)

        def _edit_dictionary():
            """Open the Dictionary & Names editor.

            ⭐ Both lists were write-only until 2026-09-26 — every "Add to
            Dict" / "Add as Name" in the suite appends and nothing took one
            back out. Tony: *"I have US set as a name on accident. It would be
            nice to be able to delete these accidents on my own."*

            ⚠️ on_change repaints the tree rather than re-running the scan by
            hand: refresh_tree re-derives the spell state itself now, and
            checker_for() is keyed on the word list, so removing a word here
            clears (or restores) its highlights on the very next paint.
            """
            from modules.dictionary_editor import show_dictionary_editor
            show_dictionary_editor(app, editor,
                                   on_change=lambda: refresh_tree(cues))

        # ⚠️ ONE ampersand. Tk menu labels are literal — mnemonics come from
        # `underline=`, not from `&`. "Dictionary && Names..." would render the
        # double ampersand verbatim; that escaping is a Qt habit.
        filter_menu.add_command(label="Dictionary, Names & Acronyms...",
                                command=_edit_dictionary)

        def _find_allcaps():
            """Toggle ALL CAPS highlighting: on if any are found, off if none."""
            if not cues:
                messagebox.showinfo("Find ALL CAPS", "No subtitle loaded.",
                                    parent=editor)
                return
            indices = scan_allcaps_words(cues, _known_caps())[0]
            # No modal on success — the highlighted rows ARE the result, and a
            # dialog you have to dismiss before you can look at them is pure
            # friction. The count goes to the status bar instead, so turning the
            # mode on with zero matches still says something rather than looking
            # like nothing happened. (Tony, 2026-08-06.)
            if not indices:
                caps_highlight_on[0] = False
                refresh_tree(cues)
                return
            caps_highlight_on[0] = True
            refresh_tree(cues)
            items = tree.get_children()
            first = min(indices)
            if first < len(items):
                tree.see(items[first])
                tree.selection_set(items[first])

        filter_menu.add_checkbutton(label="Find ALL CAPS Words",
                                    variable=caps_mode_var,
                                    command=_toggle_caps_mode)
        filter_menu.add_separator()
        filter_menu.add_command(label="Search/Replace List...",
                                command=lambda: _show_saved_replacements())

        def _show_saved_replacements():
            """Show dialog to manage and apply persistent search & replace pairs."""
            sd = tk.Toplevel(editor)
            sd.title("Search/Replace List")
            sd.geometry("550x450")
            sd.resizable(True, True)
            app._center_on_main(sd)
            sd.attributes('-topmost', True)

            f = ttk.Frame(sd, padding=12)
            f.pack(fill='both', expand=True)
            f.columnconfigure(0, weight=1)
            f.rowconfigure(1, weight=1)

            # ── Add new pair ──
            add_f = ttk.LabelFrame(f, text="Add Replacement", padding=6)
            add_f.grid(row=0, column=0, sticky='ew', pady=(0, 8))

            af = ttk.Frame(add_f)
            af.pack(fill='x')
            ttk.Label(af, text="Find:").pack(side='left', padx=(0, 4))
            sr_find = tk.StringVar()
            sr_find_entry = ttk.Entry(af, textvariable=sr_find, width=18)
            sr_find_entry.pack(side='left', padx=(0, 8))
            ttk.Label(af, text="Replace:").pack(side='left', padx=(0, 4))
            sr_repl = tk.StringVar()
            sr_repl_entry = ttk.Entry(af, textvariable=sr_repl, width=18)
            sr_repl_entry.pack(side='left', padx=(0, 8))
            sr_case = tk.BooleanVar(value=False)
            ttk.Checkbutton(af, text="Aa", variable=sr_case).pack(side='left', padx=(0, 4))

            def _add_pair():
                find = sr_find.get()
                if not find:
                    return
                repl = sr_repl.get()
                pair = [find, repl, sr_case.get()]
                if pair not in app.custom_replacements:
                    app.custom_replacements.append(pair)
                    app.save_preferences()
                _refresh_list()
                sr_find.set('')
                sr_repl.set('')

            ttk.Button(af, text="Add", command=_add_pair, width=5).pack(side='left', padx=2)

            # ── List ──
            list_f = ttk.Frame(f)
            list_f.grid(row=1, column=0, sticky='nsew')
            list_f.columnconfigure(0, weight=1)
            list_f.rowconfigure(0, weight=1)

            columns = ('find', 'replace', 'case')
            sr_tree = ttk.Treeview(list_f, columns=columns, show='headings', height=10)
            sr_tree.grid(row=0, column=0, sticky='nsew')
            sr_tree.heading('find', text='Find')
            sr_tree.heading('replace', text='Replace With')
            sr_tree.heading('case', text='Case')
            sr_tree.column('find', width=180, minwidth=100)
            sr_tree.column('replace', width=180, minwidth=100)
            sr_tree.column('case', width=50, minwidth=40, anchor='center')

            sr_scroll = ttk.Scrollbar(list_f, orient='vertical', command=sr_tree.yview)
            sr_scroll.grid(row=0, column=1, sticky='ns')
            sr_tree.configure(yscrollcommand=sr_scroll.set)

            def _refresh_list():
                sr_tree.delete(*sr_tree.get_children())
                for i, pair in enumerate(app.custom_replacements):
                    find, repl = pair[0], pair[1]
                    case = 'Yes' if (len(pair) > 2 and pair[2]) else 'No'
                    sr_tree.insert('', 'end', iid=str(i),
                                  values=(find, repl, case))

            def _remove_selected():
                sel = sr_tree.selection()
                if not sel:
                    return
                indices = sorted([int(s) for s in sel], reverse=True)
                for idx in indices:
                    if idx < len(app.custom_replacements):
                        del app.custom_replacements[idx]
                app.save_preferences()
                _refresh_list()

            def _clear_all():
                if messagebox.askyesno("Clear All",
                    "Remove all saved replacements?", parent=sd):
                    app.custom_replacements.clear()
                    app.save_preferences()
                    _refresh_list()

            # ── Buttons ──
            btn_f = ttk.Frame(f)
            btn_f.grid(row=2, column=0, sticky='ew', pady=(8, 0))

            def _apply_all():
                if not app.custom_replacements:
                    messagebox.showinfo("No Replacements",
                        "No saved replacements to apply.", parent=sd)
                    return
                push_undo()
                total_count = 0
                for pair in app.custom_replacements:
                    find, repl = pair[0], pair[1]
                    case_sensitive = len(pair) > 2 and pair[2]
                    for cue in cues:
                        old = cue['text']
                        if case_sensitive:
                            cue['text'] = cue['text'].replace(find, repl)
                        else:
                            cue['text'] = re.sub(re.escape(find), lambda m: repl,
                                                 cue['text'], flags=re.IGNORECASE)
                        if cue['text'] != old:
                            total_count += 1
                refresh_tree(cues)
                app.add_log(f"Applied {len(app.custom_replacements)} replacement rule(s), "
                             f"{total_count} cue(s) changed", 'INFO')
                messagebox.showinfo("Replacements Applied",
                    f"Applied {len(app.custom_replacements)} rule(s)\n"
                    f"{total_count} cue(s) modified", parent=sd)

            ttk.Button(btn_f, text="▶ Apply All", command=_apply_all).pack(side='left', padx=2)
            ttk.Button(btn_f, text="Remove", command=_remove_selected).pack(side='left', padx=2)
            ttk.Button(btn_f, text="Clear All", command=_clear_all).pack(side='left', padx=2)
            ttk.Button(btn_f, text="Close", command=sd.destroy).pack(side='right', padx=2)

            _refresh_list()

        def _show_spell_check():
            """Incremental spell check — scans and fixes as it goes."""
            if not cues:
                messagebox.showinfo("Spell Check", "No subtitle loaded.",
                                    parent=editor)
                return

            # ── Initialize spell checker ──
            try:
                from spellchecker import SpellChecker
            except ImportError:
                if messagebox.askyesno("Missing Package",
                    "pyspellchecker is not installed.\n\n"
                    "Would you like to install it now?",
                    parent=editor):
                    try:
                        _pip_result = subprocess.run(
                            [sys.executable, '-m', 'pip', 'install',
                             '--user', '--break-system-packages', 'pyspellchecker'],
                            capture_output=True, text=True, timeout=60)
                        if _pip_result.returncode == 0:
                            from spellchecker import SpellChecker
                        else:
                            messagebox.showerror("Install Failed",
                                f"pip install failed:\n{_pip_result.stderr[-300:]}",
                                parent=editor)
                            return
                    except Exception as _e:
                        messagebox.showerror("Install Failed",
                            f"Could not install pyspellchecker:\n{_e}",
                            parent=editor)
                        return
                else:
                    return

            from modules.spell_checker import (is_dropped_g, is_ok_contraction,
                                               iter_words, miscased_name,
                                               settle_compounds,
                                               name_case_lut)

            spell = SpellChecker()
            all_names = app.custom_cap_words + temp_cap_words
            known = [w.lower() for w in all_names + app.custom_spell_words]
            if known:
                spell.word_frequency.load_words(known)
            # The authority for how each proper noun is really written. Rebuilt
            # by _do_add_name so a name added mid-scan starts being enforced on
            # the cues still ahead of the cursor.
            cap_lut = name_case_lut(all_names)

            # ── Scan state ──
            scan_cue = [0]        # current cue index being scanned
            scan_word = [0]       # current word index within the cue
            ignored = set()
            error_count = [0]
            cues_checked = [0]

            # ── Build dialog ──
            sd = tk.Toplevel(editor)
            sd.withdraw()
            sd.title("Spell Check")
            # 560 not 500: the dictionary buttons now carry the current word in
            # their labels, and two of those plus Close overflowed a 500px row on
            # longer words. Truncation caps the label; this caps the worst case.
            sd.geometry("560x440")
            sd.resizable(True, True)
            sd.update_idletasks()
            # Center on editor window
            ew, eh = editor.winfo_width(), editor.winfo_height()
            ex, ey = editor.winfo_x(), editor.winfo_y()
            sw, sh = 560, 440
            sd.geometry(f"{sw}x{sh}+{ex + (ew - sw)//2}+{ey + (eh - sh)//2}")
            sd.deiconify()
            sd.attributes('-topmost', True)

            sf = ttk.Frame(sd, padding=12)
            sf.pack(fill='both', expand=True)
            sf.columnconfigure(1, weight=1)
            _sp = {'padx': 6, 'pady': 4}

            stats_lbl = ttk.Label(sf, text="Scanning...",
                                  font=('Helvetica', 9))
            stats_lbl.grid(row=0, column=0, columnspan=2, sticky='w', **_sp)

            # Not a constant label any more: a wrong-case name is a different
            # finding from an unknown word, and saying "Not in dictionary"
            # over a word that IS in the dictionary would be a plain lie.
            kind_var = tk.StringVar(value="Not in dictionary:")
            ttk.Label(sf, textvariable=kind_var,
                      font=('Helvetica', 10, 'bold')).grid(
                          row=1, column=0, sticky='w', **_sp)
            word_var = tk.StringVar()
            ttk.Entry(sf, textvariable=word_var, state='readonly',
                      font=('Courier', 12)).grid(
                          row=1, column=1, sticky='ew', **_sp)

            ttk.Label(sf, text="Context:").grid(
                row=2, column=0, sticky='nw', **_sp)
            ctx_var = tk.StringVar()
            ttk.Label(sf, textvariable=ctx_var, wraplength=380,
                      font=('Helvetica', 9),
                      foreground='gray').grid(
                          row=2, column=1, sticky='w', **_sp)

            ttk.Label(sf, text="Suggestions:").grid(
                row=3, column=0, sticky='nw', **_sp)
            sug_fr = ttk.Frame(sf)
            sug_fr.grid(row=3, column=1, sticky='nsew', **_sp)
            sug_fr.rowconfigure(0, weight=1)
            sug_fr.columnconfigure(0, weight=1)
            sf.rowconfigure(3, weight=1)

            sug_lb = tk.Listbox(sug_fr, height=6, font=('Courier', 10))
            sug_lb.grid(row=0, column=0, sticky='nsew')
            sug_sc = ttk.Scrollbar(sug_fr, orient='vertical',
                                   command=sug_lb.yview)
            sug_sc.grid(row=0, column=1, sticky='ns')
            sug_lb.configure(yscrollcommand=sug_sc.set)

            replace_var = tk.StringVar()
            def on_sug_sel(evt):
                sel = sug_lb.curselection()
                if sel:
                    replace_var.set(sug_lb.get(sel[0]))
            sug_lb.bind('<<ListboxSelect>>', on_sug_sel)

            ttk.Label(sf, text="Replace with:").grid(
                row=4, column=0, sticky='w', **_sp)
            ttk.Entry(sf, textvariable=replace_var,
                      font=('Courier', 11)).grid(
                          row=4, column=1, sticky='ew', **_sp)

            bf = ttk.Frame(sf)
            bf.grid(row=5, column=0, columnspan=2, sticky='ew',
                    pady=(8, 0))

            # ── Incremental scanner ──
            def _find_next():
                """Scan forward from current position for the next error.
                Returns (cue_idx, word, candidates, kind) or None.

                `kind` is 'spelling' (the dictionary does not know the word) or
                'caps' (the word IS known, as a name, but written in the wrong
                case). They are different problems with different confidence:
                a spelling candidate is a guess, a caps candidate is the exact
                string Tony stored in the name list. The UI says which.

                ⚠️ THE CAPS CHECK MUST RUN ON WORDS THE DICTIONARY ACCEPTS —
                that is the entire point, and it is why the word loop is no
                longer nested inside `if unknown:`. A name in custom_cap_words
                is by construction a known word, so anything gated on being
                unknown can never see it.
                """
                ci = scan_cue[0]
                wi = scan_word[0]
                while ci < len(cues):
                    cues_checked[0] = ci + 1
                    clean = re.sub(r'<[^>]+>|\{\\[^}]+\}|♪', '',
                                   cues[ci]['text'])
                    # ⚠️ Shared with spell_checker's two scans — see WORD_RE.
                    # This was the third copy of the pattern and it carried the
                    # same curly-apostrophe bug.
                    # ⚠️ iter_words, not findall: the dropped-g rule needs to
                    # know whether the token was written `trailin'` or
                    # `trailin`, and WORD_RE drops the trailing apostrophe.
                    # Both scans in spell_checker.py use the same helper, so
                    # this dialog and the highlighter cannot disagree about
                    # what counts as an error.
                    pairs = list(iter_words(clean))
                    if pairs:
                        words = [w for w, _ in pairs]
                        unknown = settle_compounds(
                            spell, spell.unknown(words), known)
                        for j in range(wi, len(words)):
                            w, _apos = pairs[j]
                            # Ignore is per-word and covers BOTH kinds — the
                            # user said "stop showing me this word".
                            if w.lower() in ignored:
                                continue
                            # Valid contraction / possessive whose ROOT is
                            # known? Not a spelling error. "Whatever's" is
                            # correct English, and once "Vanya" is in the
                            # dictionary "Vanya's" must stop being flagged too
                            # — otherwise adding a name never covers the form
                            # it usually appears in. See is_ok_contraction().
                            # It may still be MIS-CASED, so fall through
                            # rather than skipping the word entirely.
                            if ((w.lower() in unknown or w in unknown)
                                    and not is_ok_contraction(w, spell,
                                                              known)
                                    # ...and not a dialect dropped-g form.
                                    # Same rule the highlighter applies — see
                                    # is_dropped_g. Without it here, F7 would
                                    # still stop on every "runnin'" that the
                                    # tree had already stopped colouring.
                                    and not is_dropped_g(w, _apos, spell)):
                                cands = spell.candidates(w)
                                spell_error_indices.add(ci)
                                scan_cue[0] = ci
                                scan_word[0] = j + 1
                                return (ci, w,
                                        sorted(cands) if cands else [],
                                        'spelling')
                            good = miscased_name(w, cap_lut)
                            if good:
                                spell_error_indices.add(ci)
                                scan_cue[0] = ci
                                scan_word[0] = j + 1
                                return (ci, w, [good], 'caps')
                    ci += 1
                    wi = 0
                    scan_cue[0] = ci
                    scan_word[0] = 0
                return None

            # ── Current error state ──
            current_error = [None]  # (ci, word, candidates)

            def _word_to_add():
                """Which word the dictionary buttons will actually store.

                ⚠️ "Replace with" WINS WHEN IT HAS CONTENT. Tony, 2026-08-07,
                on a cue reading "kazahrusian": *"There should be a mechanism to
                add unknown names to the name list. If it's already misspelled
                in the subtitle, you can't add it to the name list."*

                Exactly right. The scanned word is whatever the OCR produced —
                often lowercase, often wrong. The name list exists to tell the
                Fix ALL CAPS filter how a proper noun is really capitalised, so
                storing the broken form is worse than storing nothing: it
                teaches the filter the wrong answer.

                This stays unambiguous only because the BUTTON LABEL always
                shows the resolved word (see _update_add_labels). Do not add a
                silent preference here without keeping the label honest — the
                whole reason he had to ask which field the button used was that
                the UI implied one thing and the code did another.
                """
                typed = replace_var.get().strip()
                if typed:
                    return typed
                return current_error[0][1] if current_error[0] else ''

            def _count_changes(scanned, corrected):
                """How many cues would ACTUALLY change — not how many match.

                ⚠️ Counting matches overstates it. A cue that already reads
                "Kazahrusian" matches case-insensitively but rewrites to itself,
                so a match count of 3 next to 2 real edits is a small lie in the
                one place the user is deciding whether to click. Count the diff.
                """
                if not scanned or not corrected or scanned == corrected:
                    return 0
                return sum(1 for c in cues
                           if replace_word(c['text'], scanned, corrected)
                           != c['text'])

            def _update_add_labels(*_):
                """Keep the dictionary buttons showing the word they will add,
                and warn when adding will also rewrite the subtitle."""
                word = _word_to_add()
                if not word:
                    add_dict_btn.configure(text="Add to Dict")
                    add_name_btn.configure(text="Add as Name")
                    fix_hint.configure(text='')
                    return
                shown = word if len(word) <= 12 else word[:11] + '…'
                add_dict_btn.configure(text=f'Add "{shown}" to Dict')
                add_name_btn.configure(text=f'Add "{shown}" as Name')
                # ⚠️ ADDING A CORRECTION REWRITES THE FILE. Say so, with a count.
                # The buttons are labelled "Add", so a file-wide replace is a
                # side effect the label cannot carry — it would need ~35
                # characters. This line does the honest work instead, and it
                # doubles as an answer to "how many will it fix?" BEFORE the
                # click rather than after.
                scanned = current_error[0][1] if current_error[0] else ''
                n = _count_changes(scanned, word)
                if not n:
                    fix_hint.configure(text='')
                else:
                    verb = ('recase' if word.lower() == scanned.lower()
                            else 'fix')
                    fix_hint.configure(
                        text=f'↳ will also {verb} {n} '
                             f'cue{"" if n == 1 else "s"} of "{scanned}"')

            # NOTE: the trace that keeps these labels live is registered AFTER
            # the buttons are created (see below) — _update_add_labels touches
            # widgets that do not exist yet at this point in the build.

            def _show_next():
                """Find and display the next error."""
                result = _find_next()
                current_error[0] = result
                if result is None:
                    spell_error_indices.clear()
                    refresh_tree(cues)
                    messagebox.showinfo("Spell Check",
                        f"Spell check complete!\n"
                        f"{cues_checked[0]} cues checked, "
                        f"{error_count[0]} errors found.",
                        parent=sd)
                    sd.destroy()
                    return
                ci, w, ca, kind = result
                error_count[0] += 1
                items = tree.get_children()
                if ci < len(items):
                    ahead = min(ci + 5, len(items) - 1)
                    tree.see(items[ahead])
                    tree.selection_set(items[ci])
                    tree.after(50, lambda: tree.see(items[ci]))
                word_var.set(w)
                ctx_var.set(cues[ci]['text'].replace('\n', ' / '))
                stats_lbl.configure(
                    text=f"Checking cue {ci + 1} of {len(cues)} "
                         f"({error_count[0]} errors found)")
                sug_lb.delete(0, 'end')
                for c in ca:
                    # ⚠️ SHOW NAMES THE WAY TONY WROTE THEM. pyspellchecker's
                    # word_frequency is lowercase-only, so a custom name offered
                    # as a candidate comes back lowercased — "kazahrusan"
                    # suggests "kazahrusian", not "Kazahrusian". Accepting that
                    # verbatim inserts a wrong-case name, which is precisely the
                    # defect the caps pass exists to find, and the scanner has
                    # already advanced past this word so it would NOT be caught
                    # this run. The tool would be manufacturing its own findings.
                    #
                    # Corrected HERE, at the point the lowercase artifact is
                    # created, rather than on the way out. Anything the user
                    # TYPES is left exactly as typed: a deliberate lowercase
                    # "mark" must stay "mark" even though "Mark" is a name, and
                    # snapping the case downstream could not tell the two apart.
                    sug_lb.insert('end', cap_lut.get(c.lower(), c))
                if kind == 'caps':
                    # THE ONE DOCUMENTED EXCEPTION to the no-pre-fill rule
                    # below, and it holds only because the suggestion is not a
                    # suggestion: it is the exact string Tony put in the name
                    # list, so there is nothing to guess and no wrong answer to
                    # click. Narrow on purpose — if a future finding is ever
                    # "probably X", it does NOT get to reuse this.
                    kind_var.set("Wrong capitalization:")
                    sug_lb.selection_set(0)
                    # Read back from the listbox, not from `ca`, so the
                    # pre-filled value can never disagree with the one line the
                    # user is looking at.
                    replace_var.set(sug_lb.get(0))
                    _update_add_labels()
                    return
                kind_var.set("Not in dictionary:")
                # ⚠️ DO NOT PRE-SELECT A SUGGESTION OR PRE-FILL "Replace with".
                # This used to auto-fill the top candidate, which meant every
                # proper noun arrived with a WRONG answer already loaded and the
                # destructive button one reflex-click away. Tony hit it on
                # "Vanya" — suggestions were 'tanya' and 'vanda', and "Replace
                # with" already said 'tanya'. One click would have renamed a
                # character and lowercased her. Replace with an empty field is a
                # no-op (see _do_replace), so the safe action is now the default
                # and picking a suggestion is a deliberate act. (2026-08-07)
                replace_var.set('')
                _update_add_labels()

            def _do_replace():
                if not current_error[0]:
                    return
                ci, w, _, kind = current_error[0]
                repl = replace_var.get().strip()
                if not repl:
                    return
                push_undo()
                # count=1: fix the first whole-word hit, then let the scanner
                # find the rest. Repeated errors in one cue still resolve one
                # click at a time, because each replace removes the match the
                # next search would have found.
                # exact=True for a recase, or the count=1 gets spent on an
                # already-correct "Hirst" earlier in the same cue and the
                # broken one survives unflagged — see replace_word().
                cues[ci]['text'] = replace_word(cues[ci]['text'], w, repl,
                                                count=1, exact=(kind == 'caps'))
                refresh_tree(cues)
                # Re-check same cue from current word position
                _show_next()

            def _do_replace_all():
                if not current_error[0]:
                    return
                _, w, _, kind = current_error[0]
                repl = replace_var.get().strip()
                if not repl:
                    return
                push_undo()
                # Whole-word across every cue. The old version used
                # str.replace() — substring, file-wide — which is the most
                # destructive button in the editor pointed at the least precise
                # matcher available. replace_word() also carries the original
                # capitalisation onto each hit, so a sentence-initial "Teh"
                # becomes "The" rather than "the".
                for cue in cues:
                    cue['text'] = replace_word(cue['text'], w, repl,
                                               exact=(kind == 'caps'))
                ignored.add(w.lower())
                refresh_tree(cues)
                _show_next()

            def _do_skip():
                _show_next()

            def _do_ignore():
                if current_error[0]:
                    ignored.add(current_error[0][1].lower())
                _show_next()

            # ⚠️ BOTH HANDLERS STORE _word_to_add() (the typed correction when
            # there is one) BUT IGNORE THE SCANNED WORD. Two different words on
            # purpose: the dictionary should learn "Kazahrusian", while the
            # scanner needs to stop stopping on "kazahrusian" — otherwise adding
            # a correction leaves the broken spelling flagged forever and the
            # button appears to have done nothing.
            def _apply_correction_everywhere(scanned, corrected):
                """Rewrite every whole-word occurrence of `scanned`. Returns the
                number of cues changed.

                ⚠️ FILE-WIDE, NOT JUST THIS CUE, AND THAT IS THE SAFE CHOICE —
                which is not obvious. Tony asked: "when the user adds a name does
                it fix every other occurrence?" It has to. Adding also calls
                ignored.add(scanned), so the scanner stops offering that word
                again; if only the current cue were fixed, every OTHER broken
                occurrence would stay wrong AND never be shown again. A partial
                fix plus a permanent silence is worse than no fix at all.

                Typing a correction is a definitional act — "this word is spelled
                like this" — so it applies to the whole file, same as the name it
                writes into custom_cap_words.
                """
                if not scanned or not corrected or scanned == corrected:
                    return 0
                changed = 0
                for cue in cues:
                    new = replace_word(cue['text'], scanned, corrected)
                    if new != cue['text']:
                        cue['text'] = new
                        changed += 1
                return changed

            def _do_add_dict():
                if not current_error[0]:
                    return
                w = _word_to_add()
                scanned = current_error[0][1]
                if not w:
                    return
                if w != scanned:
                    push_undo()
                    _apply_correction_everywhere(scanned, w)
                    refresh_tree(cues)
                add_user_word(app, w)          # see add_user_word — one rule
                spell.word_frequency.load_words([w.lower()])
                ignored.add(scanned.lower())
                _show_next()

            def _do_add_name():
                if not current_error[0]:
                    return
                w = _word_to_add()
                scanned = current_error[0][1]
                if not w:
                    return
                if w != scanned:
                    push_undo()
                    _apply_correction_everywhere(scanned, w)
                    refresh_tree(cues)
                add_user_word(app, w, as_name=True)   # see add_user_word
                spell.word_frequency.load_words([w.lower()])
                # Teach the wrong-case check the name too, or the cues still
                # ahead of the cursor keep their broken capitalisation AND stop
                # being flagged — the exact blind spot this pass exists to
                # close, reopened one name at a time.
                cap_lut[w.lower()] = w
                app.save_preferences()
                ignored.add(scanned.lower())
                _show_next()

            bf1 = ttk.Frame(bf)
            bf1.pack(fill='x')
            ttk.Button(bf1, text="Replace", command=_do_replace,
                       width=10).pack(side='left', padx=2)
            ttk.Button(bf1, text="Replace All",
                       command=_do_replace_all,
                       width=10).pack(side='left', padx=2)
            ttk.Button(bf1, text="Skip", command=_do_skip,
                       width=6).pack(side='left', padx=2)
            ttk.Button(bf1, text="Ignore", command=_do_ignore,
                       width=8).pack(side='left', padx=2)

            bf2 = ttk.Frame(bf)
            bf2.pack(fill='x', pady=(4, 0))
            # No fixed width — the labels carry the current word and have to grow.
            # Both act on the "Not in dictionary" word, never on "Replace with";
            # _show_next() rewrites these so that is visible instead of implied.
            #   Add to Dict → custom_spell_words        (stop flagging it)
            #   Add as Name → + custom_cap_words        (also shields it from the
            #                                            Fix ALL CAPS filter)
            add_dict_btn = ttk.Button(bf2, text="Add to Dict",
                                      command=_do_add_dict)
            add_dict_btn.pack(side='left', padx=2)
            add_name_btn = ttk.Button(bf2, text="Add as Name",
                                      command=_do_add_name)
            add_name_btn.pack(side='left', padx=2)
            ttk.Button(bf2, text="Close", command=sd.destroy,
                       width=6).pack(side='right', padx=2)

            # Carries the side effect the "Add" labels cannot: adding a typed
            # correction rewrites the whole file, and this says how many cues
            # before the click.
            fix_hint = ttk.Label(bf, text='', font=('Helvetica', 8),
                                 foreground='#b35c00')
            fix_hint.pack(fill='x', pady=(4, 0))

            # Registered HERE, not where _update_add_labels is defined: the
            # callback configures add_dict_btn / add_name_btn, so the trace must
            # not be able to fire before they exist. Nothing writes replace_var
            # in between today, but that is an accident of ordering rather than
            # a guarantee, and a NameError inside a Tk trace fails quietly.
            replace_var.trace_add('write', _update_add_labels)

            # Start scanning immediately
            _show_next()

        editor.bind('<F7>', lambda e: _show_spell_check())

        def _highlight_spelling():
            """Highlight cues with spelling errors without opening the
            interactive correction dialog.  Useful for quickly spotting
            OCR errors at a glance."""
            if not cues:
                messagebox.showinfo("Highlight Spelling",
                                    "No subtitle loaded.",
                                    parent=editor)
                return
            from modules.spell_checker import run_spell_highlight_scan
            # ⚠️ This one probe runs NOT quiet, because it is the only place the
            # "pyspellchecker is not installed — install it?" offer can still be
            # made. refresh_tree's rescan has to be quiet (a modal on every
            # repaint is unusable), so without this the menu item would fail
            # silently on a machine that has never had the package.
            if run_spell_highlight_scan(app, editor, cues, spell_error_indices,
                                        quiet=False,
                                        extra_known=temp_cap_words) is None:
                return          # checker unavailable — it already said so
            spell_scanned[0] = True
            # ⭐ refresh_tree now OWNS the scan — it re-runs it, fills
            # spell_error_words / spell_name_fixes, paints the rows and updates
            # the status bar. This function's whole job is to turn the mode on.
            refresh_tree(cues)
            # NO RESULTS POPUP. Tony, 2026-08-07: "yes please remove that popup.
            # It's not needed." Same call he made on the ALL CAPS highlighter the
            # day before — this tool's whole job is to colour rows, and a modal
            # you have to dismiss before you can look at them is working against
            # the one thing it does. The count now lives in the status bar next
            # to "N ALL CAPS", which is where the eye already goes.
            # The "no errors found" popup went too: the status bar says
            # "0 misspelled" instead, so a clean file still gives feedback
            # without stealing focus.
            # ⚠️ Jump using spell_error_indices, not the scan's return value:
            # a cue whose ONLY fault is a wrong-case name is in the index set
            # but not in errors_by_cue, and skipping past it would make the
            # highlight and the jump disagree about what an error is.
            if spell_error_indices:
                first = min(spell_error_indices)
                items = tree.get_children()
                if first < len(items):
                    tree.see(items[first])
                    tree.selection_set(items[first])

        # ── Edit menu ──
        edit_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Edit", menu=edit_menu)
        edit_menu.add_command(label="Undo                Ctrl+Z", command=do_undo)
        edit_menu.add_command(label="Redo                Ctrl+Y", command=do_redo)
        edit_menu.add_command(label="Reset to Original", command=undo_all)
        edit_menu.add_separator()

        def delete_selected():
            nonlocal cues
            selected = tree.selection()
            if not selected:
                return
            # Remember position for auto-select after delete
            next_idx = min(int(s) for s in selected)
            push_undo()
            indices_to_remove = set(int(s) for s in selected)
            cues = [c for i, c in enumerate(cues) if i not in indices_to_remove]
            refresh_tree(cues)
            # Auto-select the next cue so the user can keep deleting
            if cues:
                select_idx = min(next_idx, len(cues) - 1)
                iid = str(select_idx)
                tree.selection_set(iid)
                tree.focus(iid)
                tree.see(iid)

        def format_selected(tag):
            """Apply <tag> to every selected cue.

            Tony, 2026-08-10: *"can we select multiple cues and make them all
            italic? ... being able to select multiple cues would be a huge
            help."* Whole scenes of narration or song lyrics are italic
            together; doing them one double-click at a time is the slow path.

            ⚠️ Toggles as a GROUP, not per-cue. If EVERY selected cue is
            already wrapped, the whole selection unwraps. Otherwise the
            unwrapped ones get wrapped and the already-wrapped are left alone.
            Per-cue toggling across a mixed selection would invert each one and
            leave it *more* mixed than it started — the opposite of the intent.

            One push_undo() for the whole batch, so Ctrl+Z takes back the
            operation rather than one cue of it.
            """
            selected = tree.selection()
            if not selected:
                return
            indices = sorted(int(s) for s in selected
                             if s.isdigit() and int(s) < len(cues))
            indices = [i for i in indices if (cues[i].get('text') or '').strip()]
            if not indices:
                return

            all_wrapped = all(has_srt_tag(cues[i]['text'], tag) for i in indices)

            push_undo()
            for i in indices:
                if all_wrapped or not has_srt_tag(cues[i]['text'], tag):
                    cues[i]['text'] = toggle_srt_tag(cues[i]['text'], tag)

            refresh_tree(cues)
            # refresh_tree rebuilds the rows, so the selection has to be put
            # back or the next shortcut press would act on nothing.
            for i in indices:
                tree.selection_add(str(i))
            if indices:
                tree.focus(str(indices[0]))
                tree.see(str(indices[0]))
            _rebuild_stats()

        def split_selected():
            nonlocal cues
            selected = tree.selection()
            if len(selected) != 1:
                messagebox.showinfo("Split", "Select exactly one cue to split.",
                                    parent=editor)
                return
            idx = int(selected[0])
            cue = cues[idx]
            text = cue['text']
            lines = text.split('\n')
            if len(lines) < 2:
                mid = len(text) // 2
                space_pos = text.rfind(' ', 0, mid + 10)
                if space_pos > mid - 20:
                    mid = space_pos
                text1 = text[:mid].rstrip()
                text2 = text[mid:].lstrip()
            else:
                mid_line = len(lines) // 2
                text1 = '\n'.join(lines[:mid_line])
                text2 = '\n'.join(lines[mid_line:])
            if not text1 or not text2:
                return
            push_undo()
            start_ms = srt_ts_to_ms(cue['start'])
            end_ms = srt_ts_to_ms(cue['end'])
            mid_ms = (start_ms + end_ms) // 2
            cue1 = {**cue, 'text': text1, 'end': ms_to_srt_ts(mid_ms)}
            cue2 = {**cue, 'text': text2, 'start': ms_to_srt_ts(mid_ms + 1)}
            cues[idx:idx + 1] = [cue1, cue2]
            refresh_tree(cues)

        def join_selected():
            nonlocal cues
            selected = sorted(tree.selection(), key=int)
            if len(selected) < 2:
                messagebox.showinfo("Join", "Select two or more consecutive cues to join.",
                                    parent=editor)
                return
            indices = [int(s) for s in selected]
            for i in range(1, len(indices)):
                if indices[i] != indices[i - 1] + 1:
                    messagebox.showwarning("Join",
                        "Selected cues must be consecutive.", parent=editor)
                    return
            push_undo()
            first = cues[indices[0]]
            last = cues[indices[-1]]
            merged_text = ' '.join(cues[i]['text'] for i in indices)
            merged = {**first, 'end': last['end'], 'text': merged_text}
            cues[indices[0]:indices[-1] + 1] = [merged]
            refresh_tree(cues)

        edit_menu.add_command(label="Delete Selected     Del", command=delete_selected)
        edit_menu.add_command(label="Split Cue", command=split_selected)
        edit_menu.add_command(label="Join Selected Cues", command=join_selected)

        # ── Timing menu ──
        def show_timing_dialog():
            td = tk.Toplevel(editor)
            td.title("Timing Adjustment")
            td.geometry("440x380")
            td.transient(editor)
            app._center_on_main(td)
            td.resizable(False, False)
            td.attributes('-topmost', True)

            of = ttk.LabelFrame(td, text="Offset (shift all timestamps)", padding=8)
            of.pack(fill='x', padx=10, pady=(10, 5))
            offset_var = tk.StringVar(value="0")
            ttk.Label(of, text="Milliseconds (+/−):").pack(side='left')
            ttk.Entry(of, textvariable=offset_var, width=10).pack(side='left', padx=4)

            def apply_offset():
                nonlocal cues
                try:
                    ms = int(offset_var.get())
                except ValueError:
                    messagebox.showwarning("Invalid", "Enter a number in milliseconds.",
                                           parent=td)
                    return
                if ms == 0:
                    return
                push_undo()
                cues = shift_timestamps(cues, ms)
                refresh_tree(cues)
                direction = "forward" if ms > 0 else "backward"
                app.add_log(f"Shifted timestamps {direction} by {abs(ms)}ms", 'INFO')
                td.destroy()

            ttk.Button(of, text="Apply", command=apply_offset).pack(side='right')

            sf = ttk.LabelFrame(td, text="Stretch (scale timestamps)", padding=8)
            sf.pack(fill='x', padx=10, pady=5)
            stretch_var = tk.StringVar(value="1.0")
            ttk.Label(sf, text="Factor:").pack(side='left')
            ttk.Entry(sf, textvariable=stretch_var, width=10).pack(side='left', padx=4)

            def apply_stretch():
                nonlocal cues
                try:
                    factor = float(stretch_var.get())
                except ValueError:
                    messagebox.showwarning("Invalid", "Enter a decimal number (e.g. 1.04).",
                                           parent=td)
                    return
                if factor <= 0:
                    messagebox.showwarning("Invalid", "Factor must be positive.", parent=td)
                    return
                if factor == 1.0:
                    return
                push_undo()
                cues = stretch_timestamps(cues, factor)
                refresh_tree(cues)
                app.add_log(f"Stretched timestamps by factor {factor}", 'INFO')
                td.destroy()

            ttk.Button(sf, text="Apply", command=apply_stretch).pack(side='right')

            # ── Two-Point Sync ──
            tp = ttk.LabelFrame(td, text="Two-Point Sync (fix offset + drift)", padding=8)
            tp.pack(fill='x', padx=10, pady=5)

            ttk.Label(tp, text="Pick two cues and enter the correct start times.\n"
                              "All timestamps will be linearly adjusted.",
                      font=('Helvetica', 8), foreground='gray').pack(anchor='w')

            tp_grid = ttk.Frame(tp)
            tp_grid.pack(fill='x', pady=(4, 0))
            tp_grid.columnconfigure(2, weight=1)

            # Point A
            ttk.Label(tp_grid, text="Point A — Cue #:").grid(row=0, column=0, sticky='w', padx=(0, 4), pady=2)
            tp_a_cue = tk.StringVar(value="1")
            ttk.Entry(tp_grid, textvariable=tp_a_cue, width=6).grid(row=0, column=1, sticky='w', pady=2)
            ttk.Label(tp_grid, text="Correct time:").grid(row=0, column=2, sticky='e', padx=(8, 4), pady=2)
            tp_a_time = tk.StringVar(value="00:00:00,000")
            ttk.Entry(tp_grid, textvariable=tp_a_time, width=14).grid(row=0, column=3, sticky='w', pady=2)

            # Point B
            ttk.Label(tp_grid, text="Point B — Cue #:").grid(row=1, column=0, sticky='w', padx=(0, 4), pady=2)
            tp_b_cue = tk.StringVar(value=str(len(cues)))
            ttk.Entry(tp_grid, textvariable=tp_b_cue, width=6).grid(row=1, column=1, sticky='w', pady=2)
            ttk.Label(tp_grid, text="Correct time:").grid(row=1, column=2, sticky='e', padx=(8, 4), pady=2)
            tp_b_time = tk.StringVar(value="00:00:00,000")
            ttk.Entry(tp_grid, textvariable=tp_b_time, width=14).grid(row=1, column=3, sticky='w', pady=2)

            def _fill_current(var_cue, var_time):
                """Fill the time field with the current start time of the selected cue."""
                try:
                    idx = int(var_cue.get()) - 1
                    if 0 <= idx < len(cues):
                        var_time.set(cues[idx]['start'])
                        # Highlight the cue in the tree
                        items = tree.get_children()
                        if idx < len(items):
                            tree.see(items[idx])
                            tree.selection_set(items[idx])
                except (ValueError, IndexError):
                    pass

            fill_f = ttk.Frame(tp)
            fill_f.pack(fill='x', pady=(4, 0))
            ttk.Button(fill_f, text="Get A", width=6,
                       command=lambda: _fill_current(tp_a_cue, tp_a_time)).pack(side='left', padx=2)
            ttk.Button(fill_f, text="Get B", width=6,
                       command=lambda: _fill_current(tp_b_cue, tp_b_time)).pack(side='left', padx=2)
            ttk.Label(fill_f, text="(fills current time for that cue)",
                      font=('Helvetica', 8), foreground='gray').pack(side='left', padx=8)

            def apply_two_point():
                nonlocal cues
                try:
                    idx_a = int(tp_a_cue.get()) - 1
                    idx_b = int(tp_b_cue.get()) - 1
                except ValueError:
                    messagebox.showwarning("Invalid", "Enter cue numbers.", parent=td)
                    return
                if idx_a < 0 or idx_a >= len(cues) or idx_b < 0 or idx_b >= len(cues):
                    messagebox.showwarning("Invalid",
                        f"Cue numbers must be between 1 and {len(cues)}.", parent=td)
                    return
                if idx_a == idx_b:
                    messagebox.showwarning("Invalid",
                        "Point A and B must be different cues.", parent=td)
                    return
                try:
                    ms_a = srt_ts_to_ms(tp_a_time.get())
                    ms_b = srt_ts_to_ms(tp_b_time.get())
                except Exception:
                    messagebox.showwarning("Invalid",
                        "Enter times in SRT format: HH:MM:SS,mmm", parent=td)
                    return
                push_undo()
                cues = two_point_sync(cues, idx_a, ms_a, idx_b, ms_b)
                refresh_tree(cues)
                app.add_log(f"Two-point sync: cue #{idx_a+1} → {tp_a_time.get()}, "
                             f"cue #{idx_b+1} → {tp_b_time.get()}", 'INFO')
                td.destroy()

            ttk.Button(fill_f, text="Apply Sync", command=apply_two_point).pack(side='right', padx=2)

            ttk.Button(td, text="Close", command=td.destroy).pack(pady=(5, 10))

        timing_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Timing", menu=timing_menu)
        timing_menu.add_command(label="Offset / Stretch...", command=show_timing_dialog)
        timing_menu.add_command(label="Smart Sync...",
                                command=lambda: _show_smart_sync())

        # ── Quick Sync submenu ──
        quick_sync_menu = tk.Menu(timing_menu, tearoff=0)
        timing_menu.add_cascade(label="Quick Sync", menu=quick_sync_menu)

        def _quick_sync_first_cue():
            """Shift all cues so the first cue starts at a user-specified time.
            Includes an embedded mpv player for marking the exact time."""
            if not cues:
                messagebox.showinfo("No Subtitles", "Load subtitles first.",
                                    parent=editor)
                return

            qd = tk.Toplevel(editor)
            qd.title("Quick Sync — Set First Cue Time")
            qd.geometry("720x620")
            qd.minsize(640, 540)
            qd.resizable(True, True)
            app._center_on_main(qd)

            f = ttk.Frame(qd, padding=10)
            f.pack(fill='both', expand=True)
            f.columnconfigure(1, weight=1)
            f.rowconfigure(2, weight=1)  # video frame expands

            first_cue = cues[0]
            current_start = first_cue['start']
            preview_text = first_cue['text'].replace('\n', ' ')
            if len(preview_text) > 60:
                preview_text = preview_text[:57] + '...'

            # ── Video file ──
            ttk.Label(f, text="Video file:").grid(
                row=0, column=0, sticky='w', padx=4, pady=2)
            _qs_vpath = tk.StringVar()
            # Try to find video automatically
            try:
                if hasattr(editor, '_qs_last_video') and editor._qs_last_video:
                    _qs_vpath.set(editor._qs_last_video)
                elif current_path[0]:
                    _sub_dir = os.path.dirname(current_path[0])
                    _sub_stem = os.path.splitext(
                        os.path.basename(current_path[0]))[0]
                    for _i in range(3):
                        _dot = _sub_stem.rfind('.')
                        if _dot > 0:
                            _sub_stem = _sub_stem[:_dot]
                        else:
                            break
                    for ext in VIDEO_EXTENSIONS:
                        _vp = os.path.join(_sub_dir, _sub_stem + ext)
                        if os.path.isfile(_vp):
                            _qs_vpath.set(_vp)
                            break
            except Exception:
                pass

            _vpath_entry = ttk.Entry(f, textvariable=_qs_vpath)
            _vpath_entry.grid(row=0, column=1, sticky='ew', padx=4, pady=2)

            def _qs_browse():
                init_dir = os.path.dirname(_qs_vpath.get()) if _qs_vpath.get() \
                    else (os.path.dirname(current_path[0]) if current_path[0] else '')
                p = None
                if shutil.which('zenity'):
                    try:
                        cmd = ['zenity', '--file-selection',
                               '--title', 'Select Video File',
                               '--file-filter',
                               'Video files|*.mkv *.mp4 *.avi *.mov *.ts *.m2ts *.mts *.webm *.wmv *.flv',
                               '--file-filter', 'All files|*']
                        if init_dir:
                            cmd += ['--filename', init_dir + '/']
                        r = subprocess.run(cmd, capture_output=True,
                                           text=True, timeout=120)
                        if r.returncode == 0 and r.stdout.strip():
                            p = r.stdout.strip()
                    except Exception:
                        pass
                if not p:
                    p = ask_open_file(
                        parent=qd, title="Select Video File",
                        initialdir=init_dir or None,
                        filetypes=[("Video files",
                                    "*.mkv *.mp4 *.avi *.mov *.ts *.m2ts"),
                                   ("All files", "*.*")])
                if p:
                    _qs_vpath.set(p)
                    # Auto-load the video after browse selection
                    qd.after(100, _play_video)
            ttk.Button(f, text="Browse...", command=_qs_browse).grid(
                row=0, column=2, padx=4, pady=2)

            # ── Embedded video player frame ──
            video_border = ttk.Frame(f, relief='sunken', borderwidth=2)
            video_border.grid(row=2, column=0, columnspan=3,
                              sticky='nsew', padx=4, pady=4)
            video_frame = tk.Frame(video_border, bg='black',
                                   width=640, height=360)
            video_frame.pack(fill='both', expand=True)
            video_frame.pack_propagate(False)

            _placeholder_label = tk.Label(video_frame,
                text="Drop a video file here or click Browse",
                bg='black', fg='#666', font=('Helvetica', 12))

            # ── Drag-and-drop support ──
            def _on_qs_drop(event):
                """Handle video files dropped onto the Quick Sync dialog."""
                raw = event.data
                paths = []
                if 'file://' in raw:
                    from urllib.parse import unquote, urlparse
                    for line in raw.splitlines():
                        line = line.strip()
                        if line.startswith('file://'):
                            decoded = unquote(urlparse(line).path)
                            if decoded:
                                paths.append(decoded)
                else:
                    i = 0
                    while i < len(raw):
                        if raw[i] == '{':
                            depth = 1
                            end = i + 1
                            while end < len(raw) and depth > 0:
                                if raw[end] == '{':
                                    depth += 1
                                elif raw[end] == '}':
                                    depth -= 1
                                end += 1
                            paths.append(raw[i + 1:end - 1])
                            i = end + 1 if end < len(raw) else end
                        elif raw[i] == ' ':
                            i += 1
                        else:
                            end = raw.find(' ', i)
                            if end == -1:
                                end = len(raw)
                            paths.append(raw[i:end])
                            i = end + 1

                # Find first video file in dropped paths
                for p in paths:
                    if os.path.isfile(p):
                        ext = os.path.splitext(p)[1].lower()
                        if ext in VIDEO_EXTENSIONS:
                            _qs_vpath.set(p)
                            qd.after(100, _play_video)
                            return

            try:
                qd.drop_target_register(DND_FILES)
                qd.dnd_bind('<<Drop>>', _on_qs_drop)
            except Exception:
                pass  # tkinterdnd2 not available
            _placeholder_label.place(relx=0.5, rely=0.5, anchor='center')

            # ── mpv player integration ──
            import tempfile as _qs_tempfile
            import socket as _qs_socket
            import json as _qs_json

            _mpv_proc = [None]
            _mpv_socket_path = os.path.join(
                _qs_tempfile.gettempdir(),
                f'docflix_mpv_{os.getpid()}')

            def _mpv_cmd(command_list):
                """Send a command to mpv via IPC and return the response."""
                try:
                    sock = _qs_socket.socket(
                        _qs_socket.AF_UNIX, _qs_socket.SOCK_STREAM)
                    sock.settimeout(2)
                    sock.connect(_mpv_socket_path)
                    payload = _qs_json.dumps(
                        {"command": command_list}) + '\n'
                    sock.sendall(payload.encode())
                    data = sock.recv(4096).decode()
                    sock.close()
                    return _qs_json.loads(data)
                except Exception:
                    return None

            def _play_video():
                vp = _qs_vpath.get().strip()
                if not vp or not os.path.isfile(vp):
                    messagebox.showwarning("No Video",
                        "Select a video file first.", parent=qd)
                    return

                # Kill previous mpv instance if running
                if _mpv_proc[0] and _mpv_proc[0].poll() is None:
                    _mpv_proc[0].terminate()
                    _mpv_proc[0].wait(timeout=5)

                # Clean up old socket
                if os.path.exists(_mpv_socket_path):
                    try:
                        os.unlink(_mpv_socket_path)
                    except OSError:
                        pass

                # Hide placeholder
                _placeholder_label.place_forget()

                # Get the X11 window ID for embedding
                video_frame.update_idletasks()
                wid = str(video_frame.winfo_id())

                # Launch mpv embedded in the video frame
                try:
                    _mpv_proc[0] = subprocess.Popen([
                        'mpv',
                        f'--input-ipc-server={_mpv_socket_path}',
                        f'--wid={wid}',
                        '--pause',
                        '--osd-level=2',
                        '--osd-fractions',
                        '--keep-open=yes',
                        '--no-border',
                        '--cursor-autohide=1000',
                        vp
                    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    mark_btn.configure(state='normal')
                    _mute_btn.configure(text="🔊")
                    _vol_var.set(100)
                    editor._qs_last_video = vp
                except FileNotFoundError:
                    messagebox.showerror("mpv Not Found",
                        "mpv is not installed.\n\n"
                        "Install with: sudo apt install mpv", parent=qd)
                    _placeholder_label.place(relx=0.5, rely=0.5, anchor='center')
                except Exception as e:
                    messagebox.showerror("Player Error",
                        f"Could not launch mpv:\n{e}", parent=qd)
                    _placeholder_label.place(relx=0.5, rely=0.5, anchor='center')

            def _mark_time():
                """Query mpv for current playback position and fill the time field."""
                if not _mpv_proc[0] or _mpv_proc[0].poll() is not None:
                    messagebox.showinfo("Player Closed",
                        "Load the video first.", parent=qd)
                    mark_btn.configure(state='disabled')
                    pass  # player closed
                    return

                resp = _mpv_cmd(["get_property", "playback-time"])
                if resp and 'data' in resp and resp['data'] is not None:
                    seconds = resp['data']
                    ms = int(seconds * 1000)
                    time_var.set(ms_to_srt_ts(ms))
                    time_entry.select_range(0, 'end')
                else:
                    messagebox.showwarning("Could Not Read Time",
                        "Could not get playback position from mpv.\n"
                        "Make sure the video is loaded.", parent=qd)

            def _mpv_seek(amount):
                """Seek mpv by amount in seconds."""
                if not _mpv_proc[0] or _mpv_proc[0].poll() is not None:
                    return
                _mpv_cmd(["seek", str(amount), "relative+exact"])

            def _mpv_frame_step(direction='forward'):
                """Step one frame forward or backward."""
                if not _mpv_proc[0] or _mpv_proc[0].poll() is not None:
                    return
                if direction == 'forward':
                    _mpv_cmd(["frame-step"])
                else:
                    _mpv_cmd(["frame-back-step"])

            def _mpv_pause_toggle():
                """Toggle play/pause."""
                if not _mpv_proc[0] or _mpv_proc[0].poll() is not None:
                    return
                _mpv_cmd(["cycle", "pause"])

            def _on_close():
                # Kill mpv and clean up socket
                if _mpv_proc[0] and _mpv_proc[0].poll() is None:
                    _mpv_proc[0].terminate()
                    try:
                        _mpv_proc[0].wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        _mpv_proc[0].kill()
                _mpv_proc[0] = None
                if os.path.exists(_mpv_socket_path):
                    try:
                        os.unlink(_mpv_socket_path)
                    except OSError:
                        pass
                # Reset state so next open starts fresh
                editor._qs_last_video = None
                qd.destroy()

            qd.protocol("WM_DELETE_WINDOW", _on_close)

            # ── Transport controls ──
            transport_f = ttk.Frame(f)
            transport_f.grid(row=3, column=0, columnspan=3, sticky='ew', pady=(4, 0))

            _tb_w = 3
            _transport_btns = [
                ("⏮",  lambda: _mpv_seek(-5),               "Rewind 5 seconds"),
                ("◀◀", lambda: _mpv_seek(-1),               "Rewind 1 second"),
                ("◀",  lambda: _mpv_seek(-0.1),             "Rewind 100ms"),
                ("|◀", lambda: _mpv_frame_step('backward'), "Back 1 frame"),
                ("⏯",  _mpv_pause_toggle,                   "Play / Pause"),
                ("▶|", lambda: _mpv_frame_step('forward'),  "Forward 1 frame"),
                ("▶",  lambda: _mpv_seek(0.1),              "Forward 100ms"),
                ("▶▶", lambda: _mpv_seek(1),                "Forward 1 second"),
                ("⏭",  lambda: _mpv_seek(5),                "Forward 5 seconds"),
            ]
            for _sym, _cmd, _tip in _transport_btns:
                _px = 2 if _sym == "⏯" else 1
                _b = ttk.Button(transport_f, text=_sym, width=_tb_w, command=_cmd)
                _b.pack(side='left', padx=_px)
                create_tooltip(_b, _tip)

            mark_btn = ttk.Button(transport_f, text="⏱ Mark",
                                  command=_mark_time, width=6,
                                  state='disabled')
            mark_btn.pack(side='left', padx=(6, 0))
            create_tooltip(mark_btn, "Capture current playback time")

            # ── Volume controls ──
            def _mpv_toggle_mute():
                if not _mpv_proc[0] or _mpv_proc[0].poll() is not None:
                    return
                _mpv_cmd(["cycle", "mute"])
                # Update mute button label
                resp = _mpv_cmd(["get_property", "mute"])
                if resp and 'data' in resp:
                    _mute_btn.configure(text="🔇" if resp['data'] else "🔊")

            def _mpv_set_volume(val):
                if not _mpv_proc[0] or _mpv_proc[0].poll() is not None:
                    return
                _mpv_cmd(["set_property", "volume", float(val)])

            _mute_btn = ttk.Button(transport_f, text="🔊", width=2,
                                   command=_mpv_toggle_mute)
            _mute_btn.pack(side='right', padx=(4, 0))
            create_tooltip(_mute_btn, "Mute / Unmute")

            _vol_var = tk.DoubleVar(value=100)
            _vol_scale = ttk.Scale(transport_f, from_=0, to=100,
                                   orient='horizontal', length=80,
                                   variable=_vol_var,
                                   command=_mpv_set_volume)
            _vol_scale.pack(side='right', padx=2)
            create_tooltip(_vol_scale, "Volume")

            # ── Sync controls ──
            ttk.Separator(f, orient='horizontal').grid(
                row=4, column=0, columnspan=3, sticky='ew', pady=6)

            sync_f = ttk.Frame(f)
            sync_f.grid(row=5, column=0, columnspan=3, sticky='ew', padx=4)
            sync_f.columnconfigure(1, weight=1)

            ttk.Label(sync_f, text="First cue:",
                      font=('Helvetica', 9, 'bold')).grid(
                          row=0, column=0, sticky='w', pady=1)
            ttk.Label(sync_f, text=f'"{preview_text}"',
                      font=('Helvetica', 9), foreground='gray').grid(
                          row=0, column=1, columnspan=2, sticky='w', padx=8, pady=1)

            ttk.Label(sync_f, text="Current:").grid(
                row=1, column=0, sticky='w', pady=1)
            ttk.Label(sync_f, text=current_start,
                      font=('Courier', 10)).grid(
                          row=1, column=1, sticky='w', padx=8, pady=1)

            ttk.Label(sync_f, text="New start:").grid(
                row=2, column=0, sticky='w', pady=2)
            time_var = tk.StringVar(value=current_start)
            _time_f = ttk.Frame(sync_f)
            _time_f.grid(row=2, column=1, columnspan=2, sticky='w', padx=8, pady=2)
            time_entry = ttk.Entry(_time_f, textvariable=time_var, width=16,
                                   font=('Courier', 10))
            time_entry.pack(side='left')
            ttk.Label(_time_f, text="HH:MM:SS,mmm",
                      foreground='gray', font=('Helvetica', 8)).pack(
                          side='left', padx=8)

            offset_var = tk.StringVar(value="Offset: 0ms")
            ttk.Label(sync_f, textvariable=offset_var,
                      font=('Helvetica', 9), foreground='#666').grid(
                          row=3, column=0, columnspan=3, sticky='w', pady=1)

            def _update_offset(*_args):
                try:
                    new_ms = srt_ts_to_ms(time_var.get().strip())
                    old_ms = srt_ts_to_ms(current_start)
                    diff = new_ms - old_ms
                    sign = '+' if diff >= 0 else ''
                    offset_var.set(f"Offset: {sign}{diff}ms ({sign}{diff/1000:.1f}s)")
                except Exception:
                    offset_var.set("Offset: (invalid time format)")
            time_var.trace_add('write', _update_offset)

            # ── Action buttons ──
            btn_f = ttk.Frame(f)
            btn_f.grid(row=6, column=0, columnspan=3, sticky='ew', pady=(8, 0))

            def _apply_first_cue():
                nonlocal cues
                try:
                    new_ms = srt_ts_to_ms(time_var.get().strip())
                except Exception:
                    messagebox.showwarning("Invalid Time",
                        "Enter time in SRT format: HH:MM:SS,mmm", parent=qd)
                    return
                old_ms = srt_ts_to_ms(current_start)
                offset = new_ms - old_ms
                if offset == 0:
                    _on_close()
                    return
                push_undo()
                cues = shift_timestamps(cues, offset)
                refresh_tree(cues)
                sign = '+' if offset > 0 else ''
                app.add_log(f"Quick Sync: shifted all cues {sign}{offset}ms "
                             f"(first cue → {time_var.get().strip()})", 'SUCCESS')
                _on_close()

            time_entry.bind('<Return>', lambda e: _apply_first_cue())
            _apply_btn = ttk.Button(btn_f, text="Apply",
                                    command=_apply_first_cue, width=8)
            _apply_btn.pack(side='left', padx=2)
            create_tooltip(_apply_btn, "Shift all cues by the offset and close")
            _cancel_btn = ttk.Button(btn_f, text="Cancel",
                                     command=_on_close, width=8)
            _cancel_btn.pack(side='left', padx=2)
            create_tooltip(_cancel_btn, "Close without applying changes")

            # Auto-load video if one was detected
            if _qs_vpath.get().strip() and os.path.isfile(_qs_vpath.get().strip()):
                qd.after(300, _play_video)

        quick_sync_menu.add_command(label="Set First Cue Time...",
                                    command=_quick_sync_first_cue)

        # ── View menu ──
        view_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="View", menu=view_menu)

        def _ask_ocr_toggle():
            """The undo for the OCR prompt's "Don't ask again"."""
            try:
                prefs = load_module_prefs('subtitle_editor') or {}
                prefs[OCR_NO_CONFIRM] = not ask_ocr_var.get()
                save_module_prefs('subtitle_editor', prefs)
            except Exception:
                pass

        view_menu.add_checkbutton(label="Ask Before OCR", variable=ask_ocr_var,
                                  command=_ask_ocr_toggle)
        view_menu.add_separator()

        def _toggle_timeline_menu():
            _toggle_timeline()

        def _load_waveform_menu():
            """Load waveform from the associated video file."""
            vpath = _find_video_for_subtitle()
            if vpath:
                _load_waveform_for_video(vpath)
            else:
                # Ask user to pick a video file
                vpath = ask_open_file(
                    parent=editor,
                    title="Select Video File for Waveform",
                    filetypes=[
                        ("Video files", " ".join(f"*{e}" for e in VIDEO_EXTENSIONS)),
                        ("All files", "*.*"),
                    ],
                )
                if vpath:
                    _load_waveform_for_video(vpath)

        # ── Waveform: ONE checkable item, not two commands ──────────────
        # Tony, 2026-08-11: *"make View Waveform selectable so one click loads
        # it and then another unloads it."*
        #
        # It used to be "Load Waveform..." plus a separate "Show/Hide Timeline",
        # which meant the menu could not tell you whether a waveform was loaded,
        # and hiding the pane left mpv playing and the temp WAV on disk (see
        # WaveformTimeline.unload). One checkbutton reflects the true state and
        # genuinely releases everything when unticked.
        waveform_on = tk.BooleanVar(value=False)

        def _waveform_toggle():
            if waveform_on.get():
                _load_waveform_menu()
                # ⚠️ Re-sync from reality, not from the click. If no video was
                # found and the file dialog was cancelled, nothing loaded — a
                # tick sitting next to an empty pane is exactly the kind of lie
                # that made the old flow feel broken.
                waveform_on.set(bool(timeline_visible[0]))
            else:
                try:
                    timeline.unload()
                except Exception:
                    pass
                _hide_timeline()
                _hide_video()

        view_menu.add_checkbutton(label="Waveform", variable=waveform_on,
                                  command=_waveform_toggle,
                                  accelerator="Ctrl+T")

        def _waveform_hotkey(_e=None):
            waveform_on.set(not waveform_on.get())
            _waveform_toggle()
            return 'break'

        editor.bind('<Control-t>', _waveform_hotkey)
        editor.bind('<Control-T>', _waveform_hotkey)

        def _open_forced_subs():
            """Forced Subtitle Editor — build a forced track for mixed-language media.

            Deliberately its OWN window with its OWN span list. This editor's cue
            model IS the live editing session; a bug in the forced-subs work must
            never be able to corrupt an edit in progress. It shares the
            WaveformTimeline widget, not the state.
            """
            try:
                from .forced_subs_panel import open_forced_subs_panel
            except Exception as exc:
                messagebox.showerror(
                    "Unavailable",
                    f"Forced Subtitle Editor could not load:\n{exc}", parent=editor)
                return
            try:
                vpath = _find_video_for_subtitle()
            except Exception:
                vpath = None
            open_forced_subs_panel(editor, video_path=vpath)

        view_menu.add_separator()
        view_menu.add_command(label="Forced Subtitle Editor...",
                              command=_open_forced_subs)

        def _find_video_for_subtitle():
            """The video file for the current subtitle, or None.

            Strips language/tag suffixes off the subtitle name and looks for a
            video with the same stem beside it — "Show - S03E08 - Title.eng.srt"
            finds "Show - S03E08 - Title.mkv". Verified against Tony's library:
            96 of 96 subtitles matched exactly.

            ⚠️ RETURNING NOTHING IS A VALID, CORRECT ANSWER. There used to be a
            fallback here that globbed the directory and returned the FIRST
            video it found. In a flat season folder that is episode 1, for every
            subtitle in the season — so a single rename or an odd extension
            would have you syncing S03E08's dialogue against S01E01's audio,
            with a waveform that looks perfectly normal. The caller already
            handles None by asking the user to pick the file, which is the whole
            point: "I could not work it out" is useful, a confident wrong guess
            is not. Do not reintroduce a fallback. (2026-08-07)
            """
            if video_source and video_source[0]:
                vpath = video_source[0].get('path')
                if vpath:
                    return vpath
            if not current_path[0]:
                return None
            sub_dir = os.path.dirname(current_path[0])
            sub_stem = os.path.splitext(os.path.basename(current_path[0]))[0]
            # Peel tag suffixes one at a time (".eng", ".forced", ".sdh"),
            # checking after each — so a title containing a period is not
            # eaten before it gets a chance to match.
            for _ in range(4):
                for ext in VIDEO_EXTENSIONS:
                    candidate = os.path.join(sub_dir, sub_stem + ext)
                    if os.path.isfile(candidate):
                        return candidate
                if '.' not in sub_stem:
                    break
                sub_stem = sub_stem.rsplit('.', 1)[0]
            return None

        def _show_smart_sync():
            """Auto-sync subtitles using Whisper speech recognition."""
            import threading

            if not cues:
                messagebox.showinfo("No Subtitles", "Load subtitles first.", parent=editor)
                return

            # ⚠️ The engine is ISOLATED — a dedicated venv. The old code here
            # pip-installed faster-whisper into the user's system Python and told them
            # only "downloads ~200MB". ensure_engine_ui shows the full disclosure
            # (size for THIS machine, where it goes, what is NOT touched, how to remove
            # it) and is the single place all three whisper entry points now ask.
            from .whisper_engine import ensure_engine_ui
            if not ensure_engine_ui(editor, log=getattr(app, "add_log", None)):
                return
            vpath = _find_video_for_subtitle()

            sd = tk.Toplevel(editor)
            sd.title("Smart Sync")
            sd.geometry("560x580")
            sd.resizable(True, True)
            app._center_on_main(sd)

            f = ttk.Frame(sd, padding=12)
            f.pack(fill='both', expand=True)
            f.columnconfigure(1, weight=1)
            _sp = {'padx': 6, 'pady': 4}

            # ── Video file ──
            ttk.Label(f, text="Video file:").grid(row=0, column=0, sticky='w', **_sp)
            vpath_var = tk.StringVar(value=vpath or '')
            ttk.Entry(f, textvariable=vpath_var).grid(row=0, column=1, sticky='ew', **_sp)
            def _browse_vid():
                # Start in the subtitle's folder if available
                init_dir = ''
                if vpath_var.get():
                    init_dir = os.path.dirname(vpath_var.get())
                elif current_path[0]:
                    init_dir = os.path.dirname(current_path[0])
                # Try zenity first (better sizing), fall back to tkinter
                p = None
                if shutil.which('zenity'):
                    try:
                        cmd = ['zenity', '--file-selection',
                               '--title', 'Select Video File',
                               '--file-filter', 'Video files|*.mkv *.mp4 *.avi *.mov *.ts *.m2ts *.mts *.webm *.wmv *.flv',
                               '--file-filter', 'All files|*']
                        if init_dir:
                            cmd += ['--filename', init_dir + '/']
                        result = subprocess.run(cmd, capture_output=True,
                                                text=True, timeout=120)
                        if result.returncode == 0 and result.stdout.strip():
                            p = result.stdout.strip()
                    except Exception:
                        pass
                if not p:
                    p = ask_open_file(
                        parent=sd,
                        title="Select Video File",
                        initialdir=init_dir or None,
                        filetypes=[("Video files", "*.mkv *.mp4 *.avi *.mov *.ts *.m2ts"),
                                   ("All files", "*.*")])
                if p:
                    vpath_var.set(p)
            ttk.Button(f, text="Browse...", command=_browse_vid).grid(row=0, column=2, **_sp)

            # ── Model selection ──
            model_label = ttk.Label(f, text="Whisper model:")
            model_label.grid(row=1, column=0, sticky='w', **_sp)
            model_f = ttk.Frame(f)
            model_f.grid(row=1, column=1, columnspan=2, sticky='w', **_sp)
            model_var = tk.StringVar(value='base')
            for m, tip in [('tiny', '~75MB, fastest'),
                           ('base', '~150MB, good balance'),
                           ('small', '~500MB, more accurate')]:
                ttk.Radiobutton(model_f, text=f"{m} ({tip})",
                               variable=model_var, value=m).pack(anchor='w')

            # ── Language ──
            ttk.Label(f, text="Language:").grid(row=2, column=0, sticky='w', **_sp)
            lang_var = tk.StringVar(value='en')
            lang_f = ttk.Frame(f)
            lang_f.grid(row=2, column=1, columnspan=2, sticky='w', **_sp)
            ttk.Entry(lang_f, textvariable=lang_var, width=5).pack(side='left')
            ttk.Label(lang_f, text="(en, fr, es, de, etc. — blank = auto-detect)",
                      foreground='gray', font=('Helvetica', 8)).pack(side='left', padx=8)

            # ── Engine selection ──
            ttk.Label(f, text="Engine:").grid(row=3, column=0, sticky='w', **_sp)
            engine_f = ttk.Frame(f)
            engine_f.grid(row=3, column=1, columnspan=2, sticky='w', **_sp)
            engine_var = tk.StringVar(value='faster-whisper')

            def _on_engine_change():
                eng = engine_var.get()
                if eng == 'whisperx':
                    finetune_var.set('200')
                    finetune_hint.config(
                        text="ms  (phoneme onset is ~200ms before perceived speech)")
                    direct_rb.configure(state='normal')
                else:
                    finetune_var.set('400')
                    finetune_hint.config(
                        text="ms  (applied after sync — compensates for Whisper timing)")
                    # Direct Align requires WhisperX — switch away if selected
                    if scan_mode_var.get() == 'direct':
                        scan_mode_var.set('quick')
                    direct_rb.configure(state='disabled')
                _on_scan_mode_change()

            ttk.Radiobutton(engine_f, text="Standard (faster-whisper)",
                           variable=engine_var, value='faster-whisper',
                           command=_on_engine_change).pack(anchor='w')
            ttk.Radiobutton(engine_f,
                           text="Precise (WhisperX) — phoneme-level alignment",
                           variable=engine_var, value='whisperx',
                           command=_on_engine_change).pack(anchor='w')

            # ── Scan mode ──
            ttk.Label(f, text="Scan mode:").grid(row=4, column=0, sticky='w', **_sp)
            scan_f = ttk.Frame(f)
            scan_f.grid(row=4, column=1, columnspan=2, sticky='w', **_sp)
            scan_mode_var = tk.StringVar(value='quick')

            def _on_scan_mode_change():
                mode = scan_mode_var.get()
                if mode == 'quick':
                    seg_label.grid()
                    sample_f.grid()
                    model_label.grid()
                    model_f.grid()
                elif mode == 'full':
                    seg_label.grid_remove()
                    sample_f.grid_remove()
                    model_label.grid()
                    model_f.grid()
                else:  # direct
                    seg_label.grid_remove()
                    sample_f.grid_remove()
                    model_label.grid_remove()
                    model_f.grid_remove()

            ttk.Radiobutton(scan_f, text="Quick Scan", variable=scan_mode_var,
                           value='quick', command=_on_scan_mode_change).pack(side='left', padx=(0, 8))
            ttk.Radiobutton(scan_f, text="Full Scan (for Re-time)",
                           variable=scan_mode_var, value='full',
                           command=_on_scan_mode_change).pack(side='left', padx=(0, 8))
            direct_rb = ttk.Radiobutton(scan_f,
                           text="Direct Align",
                           variable=scan_mode_var, value='direct',
                           command=_on_scan_mode_change, state='disabled')
            direct_rb.pack(side='left')

            seg_label = ttk.Label(f, text="Segments:")
            seg_label.grid(row=5, column=0, sticky='w', **_sp)
            sample_f = ttk.Frame(f)
            sample_f.grid(row=5, column=1, columnspan=2, sticky='w', **_sp)
            segments_var = tk.StringVar(value='3')
            seg_spin = tk.Spinbox(sample_f, textvariable=segments_var, from_=1, to=20,
                        width=3)
            seg_spin.pack(side='left')
            ttk.Label(sample_f, text="× ").pack(side='left')
            sample_len_var = tk.StringVar(value='5')
            len_spin = tk.Spinbox(sample_f, textvariable=sample_len_var, from_=1, to=30,
                        width=3)
            len_spin.pack(side='left')
            ttk.Label(sample_f, text="min each",
                      foreground='gray', font=('Helvetica', 8)).pack(side='left', padx=4)

            # ── Offset adjustment ──
            ttk.Label(f, text="Fine-tune:").grid(row=6, column=0, sticky='w', **_sp)
            finetune_f = ttk.Frame(f)
            finetune_f.grid(row=6, column=1, columnspan=2, sticky='w', **_sp)
            finetune_var = tk.StringVar(value='400')
            tk.Spinbox(finetune_f, textvariable=finetune_var, from_=-2000, to=2000,
                       increment=50, width=6).pack(side='left')
            finetune_hint = ttk.Label(finetune_f,
                      text="ms  (applied after sync — compensates for Whisper timing)",
                      foreground='gray', font=('Helvetica', 8))
            finetune_hint.pack(side='left', padx=4)

            # ── Progress ──
            status_var = tk.StringVar(value="Ready — click Start to begin")
            ttk.Label(f, textvariable=status_var, wraplength=450,
                      font=('Helvetica', 9)).grid(row=7, column=0, columnspan=3, sticky='w', **_sp)

            progress_var = tk.DoubleVar(value=0)
            ttk.Progressbar(f, variable=progress_var, maximum=100,
                           mode='determinate').grid(row=8, column=0, columnspan=3,
                                                      sticky='ew', **_sp)

            # ── Results ──
            result_frame = ttk.LabelFrame(f, text="Results", padding=6)
            result_frame.grid(row=9, column=0, columnspan=3, sticky='nsew', **_sp)
            result_frame.columnconfigure(0, weight=1)
            result_frame.rowconfigure(0, weight=1)
            f.rowconfigure(9, weight=1)

            result_text = tk.Text(result_frame, height=8, wrap='word',
                                 font=('Courier', 9), state='disabled',
                                 bg='#1e1e1e', fg='#d4d4d4')
            result_text.grid(row=0, column=0, sticky='nsew')
            r_scroll = ttk.Scrollbar(result_frame, orient='vertical', command=result_text.yview)
            r_scroll.grid(row=0, column=1, sticky='ns')
            result_text.configure(yscrollcommand=r_scroll.set)

            def _rlog(msg, color='#d4d4d4'):
                result_text.configure(state='normal')
                result_text.insert('end', msg + '\n')
                result_text.see('end')
                result_text.configure(state='disabled')

            # ── Buttons ──
            btn_f = ttk.Frame(f)
            btn_f.grid(row=10, column=0, columnspan=3, sticky='ew', pady=(8, 0))

            cancel_event = threading.Event()
            sync_result = [None]
            pre_sync_cues = [None]  # snapshot before sync — for repeatable Re-time

            def _start():
                vp = vpath_var.get().strip()
                if not vp or not os.path.isfile(vp):
                    messagebox.showwarning("No Video", "Select a video file.", parent=sd)
                    return

                # Save cues before sync so Re-time/Apply can repeat with different fine-tune
                import copy as _copy
                pre_sync_cues[0] = _copy.deepcopy(cues)

                # ── Engine check ──
                # ⚠️ Both engines now run in the ISOLATED venv, so there is ONE check
                # and one dialog. This replaced ~80 lines that pip-installed whisperx
                # into the user's system Python on a background thread, having told
                # them only "(Requires PyTorch — downloads ~2GB)".
                from .whisper_engine import ensure_engine_ui
                if not ensure_engine_ui(sd, log=getattr(app, "add_log", None)):
                    return

                start_btn.configure(state='disabled')
                apply_btn.configure(state='disabled')
                cancel_event.clear()
                # Capture Tk variables on main thread before entering background thread
                lang = lang_var.get().strip() or None
                model = model_var.get()
                _scan_mode = scan_mode_var.get()
                if _scan_mode == 'direct':
                    engine_value = 'whisperx-align'
                else:
                    engine_value = engine_var.get()
                is_full_scan = _scan_mode == 'full'
                _seg_str = segments_var.get().strip()
                _len_str = sample_len_var.get().strip()
                n_segs = int(_seg_str) if _seg_str.isdigit() else 3
                s_mins = int(_len_str) if _len_str.isdigit() else 5
                _ft_str = finetune_var.get().strip().lstrip('+')
                finetune_ms = int(_ft_str) if _ft_str.lstrip('-').isdigit() else 400
                if is_full_scan or _scan_mode == 'direct':
                    n_segs = 0  # signal for full scan
                    s_mins = 0

                import time as _sync_time
                _last_ui_update = [0]

                def _progress(msg):
                    # Throttle UI updates to max 4 per second to avoid flooding Tk event queue
                    now = _sync_time.monotonic()
                    is_milestone = ('segment' in msg.lower() and '/' in msg) or \
                                   'Matched' in msg or 'Loading' in msg or \
                                   'Extracting' in msg or 'Transcribed' in msg or \
                                   'Aligning' in msg or 'alignment' in msg.lower() or \
                                   'WhisperX' in msg or 'Falling back' in msg or \
                                   'failed' in msg.lower() or 'complete' in msg.lower() or \
                                   'error' in msg.lower() or 'RESULT' in msg or \
                                   'Done' in msg or '===' in msg or 'Drift' in msg or \
                                   'Sync' in msg
                    if not is_milestone and (now - _last_ui_update[0]) < 0.25:
                        return
                    _last_ui_update[0] = now

                    def _do_update():
                        status_var.set(msg)
                        _rlog(msg)
                        import re as _re
                        m = _re.search(r'segment (\d+)/(\d+)', msg, _re.IGNORECASE)
                        if m:
                            seg_n, seg_t = int(m.group(1)), int(m.group(2))
                            progress_var.set((seg_n / seg_t) * 100)
                        m2 = _re.search(r'Matching cue (\d+)/(\d+)', msg)
                        if m2:
                            mc, mt = int(m2.group(1)), int(m2.group(2))
                            progress_var.set((mc / mt) * 100)
                        elif 'Extracting audio' in msg:
                            progress_var.set(0)
                    sd.after(0, _do_update)

                def _set_start_enabled():
                    start_btn.configure(state='normal')
                def _set_apply_enabled():
                    apply_btn.configure(state='normal')
                    progress_var.set(100)

                def _run():
                    try:
                        result = smart_sync(vp, cues, model_size=model,
                                            language=lang,
                                            num_segments=n_segs,
                                            sample_minutes=s_mins,
                                            progress_callback=_progress,
                                            cancel_event=cancel_event,
                                            engine=engine_value)
                    except Exception as _e:
                        _progress(f"Error: {_e}")
                        result = None
                    sync_result[0] = result

                    # Display results via _progress (proven reliable)
                    import time as _t
                    _t.sleep(0.3)  # let queued UI updates flush

                    if cancel_event.is_set():
                        _progress("Sync cancelled by user")
                    elif result:
                        try:
                            ro = result['offset_ms']
                            rd = result['drift_ms']
                            rm = result['matches']
                            sign = '+' if ro > 0 else ''
                            _progress(f"{'='*40}")
                            _progress(f"RESULT: Offset: {sign}{ro}ms ({sign}{ro/1000:.1f}s)")
                            _progress(f"Drift: {rd:+d}ms")
                            _progress(f"Matched: {len(rm)}/{len(cues)} cues")
                            _progress(f"{'='*40}")
                            for ci, wt, ct, sim, txt in rm[:10]:
                                _progress(f"  #{ci+1} sim={sim:.0%} "
                                          f"sub={ms_to_srt_ts(ct)[:8]} "
                                          f"audio={ms_to_srt_ts(wt)[:8]} "
                                          f"\"{txt}\"")
                            _progress(f"Done — click Apply Sync to apply {sign}{ro}ms offset")
                            sd.after(0, lambda: apply_btn.configure(state='normal'))
                            sd.after(0, lambda: retime_btn.configure(state='normal'))
                            sd.after(0, lambda: progress_var.set(100))
                        except Exception as _e:
                            _progress(f"Error displaying results: {_e}")
                    else:
                        _progress("Sync failed — no results")

                    sd.after(0, _set_start_enabled)

                t = threading.Thread(target=_run, daemon=True)
                t.start()

            def _get_finetune():
                _ft = finetune_var.get().strip().lstrip('+')
                return int(_ft) if _ft.lstrip('-').isdigit() else 400

            def _do_backup():
                backup_path = None
                if current_path[0] and os.path.isfile(current_path[0]):
                    base, ext = os.path.splitext(current_path[0])
                    backup_path = f"{base}_presync{ext}"
                    try:
                        write_srt_file(cues, backup_path)
                        _rlog(f"Backup saved: {os.path.basename(backup_path)}")
                        app.add_log(f"Pre-sync backup: {backup_path}", 'INFO')
                    except Exception as e:
                        _rlog(f"Warning: could not save backup: {e}")
                return backup_path

            def _apply():
                nonlocal cues
                if not sync_result[0]:
                    return
                offset = sync_result[0]['offset_ms']
                ft = _get_finetune()
                total_offset = offset + ft

                backup_path = _do_backup()

                # Always apply from the pre-sync snapshot so fine-tune is repeatable
                import copy as _copy
                push_undo()
                if pre_sync_cues[0] is not None:
                    cues = _copy.deepcopy(pre_sync_cues[0])
                cues = shift_timestamps(cues, total_offset)
                refresh_tree(cues)
                sign = '+' if total_offset > 0 else ''
                app.add_log(f"Smart Sync applied: {sign}{total_offset}ms "
                             f"(offset {offset:+d}ms + fine-tune {ft:+d}ms)", 'SUCCESS')
                _rlog(f"\nApplied: {sign}{total_offset}ms (offset {offset:+d} + fine-tune {ft:+d})")
                if backup_path:
                    _rlog(f"Original saved as: {os.path.basename(backup_path)}")
                status_var.set(f"Sync applied: {sign}{total_offset}ms")

            def _retime():
                nonlocal cues
                if not sync_result[0]:
                    return
                result = sync_result[0]
                matched = result['matches']
                ft = _get_finetune()

                backup_path = _do_backup()

                # Always retime from the pre-sync snapshot so fine-tune is repeatable
                import copy as _copy
                push_undo()
                if pre_sync_cues[0] is not None:
                    cues = _copy.deepcopy(pre_sync_cues[0])
                cues = retime_subtitles(cues, matched)
                # Apply fine-tune offset after re-timing
                if ft != 0:
                    cues = shift_timestamps(cues, ft)
                refresh_tree(cues)
                ft_msg = f" + fine-tune {ft:+d}ms" if ft else ""
                app.add_log(f"Re-timed {len(cues)} cues using {len(matched)} anchors{ft_msg}",
                             'SUCCESS')
                _rlog(f"\nRe-timed {len(cues)} cues using {len(matched)} anchors{ft_msg}")
                if backup_path:
                    _rlog(f"Original saved as: {os.path.basename(backup_path)}")
                status_var.set(f"Re-timed using {len(matched)} anchors{ft_msg}")

            def _cancel():
                cancel_event.set()
                status_var.set("Cancelling...")

            start_btn = ttk.Button(btn_f, text="▶ Start", command=_start, width=8)
            start_btn.pack(side='left', padx=2)
            apply_btn = ttk.Button(btn_f, text="Apply Sync", command=_apply,
                                    width=10, state='disabled')
            apply_btn.pack(side='left', padx=2)
            retime_btn = ttk.Button(btn_f, text="Re-time All", command=_retime,
                                     width=10, state='disabled')
            retime_btn.pack(side='left', padx=2)
            ttk.Button(btn_f, text="Cancel", command=_cancel, width=8).pack(side='left', padx=2)

            def _save_from_sync():
                do_save_file()
                _rlog("Saved.")
                status_var.set("Saved")

            ttk.Button(btn_f, text="💾 Save", command=_save_from_sync,
                       width=6).pack(side='right', padx=2)
            ttk.Button(btn_f, text="Close", command=sd.destroy, width=6).pack(side='right', padx=2)

        # ══════════════════════════════════════════════════════════════════════
        # Placeholder — shown when no file is loaded
        # ══════════════════════════════════════════════════════════════════════
        placeholder = ttk.Frame(editor)
        placeholder.pack(fill='both', expand=True)
        ph_label = ttk.Label(placeholder,
                             text="Open a subtitle file to begin editing\n\n"
                                  "File → Open   (Ctrl+O)\n\n"
                                  "or drag and drop a subtitle or video file here",
                             font=('Helvetica', 14),
                             foreground='gray',
                             justify='center',
                             anchor='center')
        ph_label.pack(expand=True)

        # ══════════════════════════════════════════════════════════════════════
        # Content frame — hidden until a file is loaded
        # ══════════════════════════════════════════════════════════════════════
        content_frame = ttk.Frame(editor)

        # ── Search & Replace toolbar ──
        find_var = tk.StringVar()
        replace_var = tk.StringVar()
        use_regex = tk.BooleanVar(value=False)
        wrap_around = tk.BooleanVar(value=False)
        # ⭐ Tony, 2026-10-01: *"we need to have a checkbox for case sensitive
        # finds."* Every match in this toolbar was hardcoded case-INSENSITIVE —
        # re.IGNORECASE in the regex paths, .lower() in the literal ones.
        case_sensitive = tk.BooleanVar(value=False)

        def _find_flags():
            return 0 if case_sensitive.get() else re.IGNORECASE

        def _cue_matches(text, term):
            """Does *text* contain *term* under the current options?

            ⚠️⚠️ THE ONE PLACE THIS QUESTION IS ASKED. Find, Replace and Replace
            All each used to decide it inline — six copies of the same two
            branches — which is how "case sensitive" could have ended up honoured
            by one button and ignored by another. Same lesson as add_user_word.
            """
            try:
                if use_regex.get():
                    return re.search(term, text, _find_flags()) is not None
                if case_sensitive.get():
                    return term in text
                return term.lower() in text.lower()
            except re.error:
                return False

        def do_find():
            """Select the NEXT match after the current row, not always the first.

            ⚠️⚠️ WAS: it recomputed every match and then always jumped to
            `matches[0]`. Tony, 2026-10-01: *"if you search for a word and the
            first one you find doesn't need to be changed, hitting find again
            won't continue the search."* ⭐ His diagnosis was the tell —
            *"if you click replace, it will move to the next instance"* —
            because do_replace_one starts from `tree.selection()` and Find did
            not. Find now uses the same anchor.
            """
            term = find_var.get()
            if not term:
                refresh_tree(cues)
                return
            # ⚠️ Read the selection BEFORE refresh_tree — repainting the tree
            # drops it, and then "next after here" has nothing to work from.
            sel = tree.selection()
            try:
                cur = int(sel[0]) if sel else -1
            except (TypeError, ValueError):
                cur = -1
            matches = [i for i, cue in enumerate(cues)
                       if _cue_matches(cue['text'], term)]
            refresh_tree(cues, search_indices=matches)
            if not matches:
                app.add_log(f"Search: no matches for '{term}'", 'INFO')
                return
            later = [i for i in matches if i > cur]
            if later:
                target = later[0]
            elif wrap_around.get():
                target = matches[0]
                app.add_log(f"Wrapped to the first of {len(matches)} matches",
                            'INFO')
            else:
                # Already on the last one. Stay put and say so rather than
                # silently bouncing back to the top.
                target = matches[-1]
                app.add_log(f"Last of {len(matches)} matches for '{term}' "
                            f"— tick Wrap to start again", 'INFO')
            pos = matches.index(target) + 1
            first = str(target)
            def _scroll_to_match():
                tree.selection_set(first)
                # Scroll so the match is near the middle of the view, not at the edge
                # Aim a few rows past the match so it's comfortably visible
                ahead = min(target + 5, len(cues) - 1)
                tree.see(str(ahead))
                tree.after(50, lambda: (tree.see(first), tree.selection_set(first)))
            tree.after_idle(_scroll_to_match)
            app.add_log(f"Search: match {pos} of {len(matches)} for '{term}'",
                        'INFO')

        def do_replace_one():
            """Replace the first occurrence of search term from current selection."""
            nonlocal cues
            term = find_var.get()
            repl = replace_var.get()
            if not term:
                return
            sel = tree.selection()
            start_idx = int(sel[0]) if sel else 0
            if wrap_around.get():
                order = list(range(start_idx, len(cues))) + list(range(0, start_idx))
            else:
                order = list(range(start_idx, len(cues)))
            for i in order:
                old_text = cues[i]['text']
                try:
                    if use_regex.get():
                        new_text = re.sub(term, lambda m: repl, old_text, count=1,
                                          flags=_find_flags())
                    else:
                        # Literal find + replace, preserving the rest of the line.
                        # ⚠️ Honours the Case checkbox like everything else here.
                        if case_sensitive.get():
                            pos = old_text.find(term)
                        else:
                            pos = old_text.lower().find(term.lower())
                        if pos >= 0:
                            new_text = old_text[:pos] + repl + old_text[pos + len(term):]
                        else:
                            new_text = old_text
                except re.error:
                    continue
                if new_text != old_text:
                    push_undo()
                    cues[i]['text'] = new_text
                    if not new_text.strip():
                        del cues[i]
                    refresh_tree(cues)
                    # Select and scroll to the next match
                    if wrap_around.get():
                        next_order = list(range(i + 1, len(cues))) + list(range(0, i + 1))
                    else:
                        next_order = list(range(i + 1, len(cues)))
                    for j in next_order:
                        try:
                            if _cue_matches(cues[j]['text'], term):
                                tree.see(str(j))
                                tree.selection_set(str(j))
                                break
                        except (re.error, IndexError):
                            pass
                    app.add_log(f"Replaced 1 occurrence of '{term}' → '{repl}'", 'INFO')
                    return
            app.add_log(f"No more matches found for '{term}'", 'INFO')

        def do_replace_all():
            nonlocal cues
            term = find_var.get()
            repl = replace_var.get()
            if not term:
                return
            push_undo()
            count = 0
            for cue in cues:
                old_text = cue['text']
                try:
                    if use_regex.get():
                        new_text = re.sub(term, lambda m: repl, old_text,
                                          flags=_find_flags())
                    else:
                        # Literal replace-all, honouring the Case checkbox.
                        new_text = old_text
                        lower_text = (new_text if case_sensitive.get()
                                      else new_text.lower())
                        lower_term = (term if case_sensitive.get()
                                      else term.lower())
                        result = []
                        pos = 0
                        while True:
                            idx = lower_text.find(lower_term, pos)
                            if idx == -1:
                                result.append(new_text[pos:])
                                break
                            result.append(new_text[pos:idx])
                            result.append(repl)
                            pos = idx + len(term)
                        new_text = ''.join(result)
                except re.error:
                    continue
                if new_text != old_text:
                    cue['text'] = new_text
                    count += 1
            cues = [c for c in cues if c['text'].strip()]
            refresh_tree(cues)
            app.add_log(f"Replaced {count} occurrence(s) of '{term}' → '{repl}'", 'INFO')

        search_frame = ttk.Frame(content_frame, padding=(10, 4, 10, 4))
        search_frame.pack(fill='x')

        def _add_entry_context_menu(entry):
            """Attach a right-click Cut/Copy/Paste menu to a ttk.Entry."""
            menu = tk.Menu(entry, tearoff=0)
            menu.add_command(label="Cut",
                command=lambda: entry.event_generate('<<Cut>>'))
            menu.add_command(label="Copy",
                command=lambda: entry.event_generate('<<Copy>>'))
            menu.add_command(label="Paste",
                command=lambda: entry.event_generate('<<Paste>>'))
            menu.add_separator()
            menu.add_command(label="Select All",
                command=lambda: (entry.select_range(0, 'end'),
                                 entry.icursor('end')))
            def _show(event):
                menu.tk_popup(event.x_root, event.y_root)
            entry.bind('<Button-3>', _show)

        ttk.Label(search_frame, text="Find:").pack(side='left')
        find_entry = ttk.Entry(search_frame, textvariable=find_var, width=20)
        find_entry.pack(side='left', padx=(2, 6))
        find_entry.bind('<Return>', lambda e: do_find())
        _add_entry_context_menu(find_entry)

        ttk.Label(search_frame, text="Replace:").pack(side='left')
        replace_entry = ttk.Entry(search_frame, textvariable=replace_var, width=20)
        replace_entry.pack(side='left', padx=(2, 6))
        _add_entry_context_menu(replace_entry)

        ttk.Button(search_frame, text="Find", command=do_find).pack(side='left', padx=2)
        ttk.Button(search_frame, text="Replace",
                   command=do_replace_one).pack(side='left', padx=2)
        ttk.Button(search_frame, text="Replace All",
                   command=do_replace_all).pack(side='left', padx=2)
        ttk.Checkbutton(search_frame, text="Wrap",
                        variable=wrap_around).pack(side='left', padx=(6, 2))
        # ⚠️ Applies to Find, Replace AND Replace All — they all go through
        # _cue_matches()/_find_flags(), so the box cannot be honoured by one
        # button and ignored by another.
        ttk.Checkbutton(search_frame, text="Case",
                        variable=case_sensitive).pack(side='left', padx=(2, 2))

        editor.bind('<Control-f>', lambda e: find_entry.focus_set())
        editor.bind('<Control-F>', lambda e: find_entry.focus_set())

        ttk.Separator(content_frame, orient='horizontal').pack(fill='x')

        # ── PanedWindow: (Video + Treeview) / Waveform Timeline ──
        paned = tk.PanedWindow(content_frame, orient='vertical',
                               sashwidth=6, sashrelief='raised')
        paned.pack(fill='both', expand=True, padx=10, pady=(4, 0))

        # ── Top section: horizontal split (Video | Treeview) ──
        top_paned = tk.PanedWindow(paned, orient='horizontal',
                                    sashwidth=6, sashrelief='raised')

        # ── Video panel ──
        video_panel = ttk.Frame(top_paned, relief='sunken', borderwidth=1)
        video_embed_frame = tk.Frame(video_panel, bg='black',
                                      width=320, height=240)
        video_embed_frame.pack(fill='both', expand=True)
        video_embed_frame.pack_propagate(False)
        _video_placeholder = ttk.Label(video_embed_frame,
                                        text="No video loaded\n\nUse View → Load Waveform\nto load a video file",
                                        anchor='center', justify='center')
        _video_placeholder.place(relx=0.5, rely=0.5, anchor='center')
        video_visible = [False]

        # ── Treeview ──
        tree_frame = ttk.Frame(top_paned)

        tree_scroll_y = ttk.Scrollbar(tree_frame, orient='vertical')
        tree_scroll_y.pack(side='right', fill='y')

        tree = ttk.Treeview(tree_frame, columns=('num', 'time', 'text', 'note'),
                            show='headings', yscrollcommand=tree_scroll_y.set,
                            selectmode='extended')
        tree_scroll_y.config(command=tree.yview)

        tree.heading('num', text='#')
        tree.heading('time', text='Timestamp')
        tree.heading('text', text='Text')
        # ⚠️⚠️ THE NOTE COLUMN IS NOT DECORATION — it is what makes more than one
        # signal survivable. This tree paints ONE background and the priority
        # chain below picks a single winner, so before this column existed every
        # losing tag vanished silently. That was a live defect, not a
        # hypothetical: a cue you had EDITED that also held a spelling error
        # showed pink, the MODIFIED yellow disappeared, and you lost track of
        # what you had touched with nothing to tell you.
        # ⭐ Same design as the OCR review pane (2026-09-19): whatever loses the
        # background keeps a Note marker, so nothing is ever lost — and the Note
        # can NAME the thing (`cap: lI`) where a colour can only say "something
        # here is odd".
        tree.heading('note', text='Note')
        install_cue_sort(tree, lambda: cues)
        tree.column('num', width=40, minwidth=30, stretch=False)
        tree.column('time', width=260, minwidth=220, stretch=False)
        tree.column('text', width=500, minwidth=200, stretch=True)
        tree.column('note', width=150, minwidth=90, stretch=False)
        tree.pack(fill='both', expand=True)

        # Color coding
        tree.tag_configure(TAG_MODIFIED, background='#fff3cd')
        tree.tag_configure(TAG_HI, background='#cce5ff')
        tree.tag_configure(TAG_TAGS, background='#f8d7da')
        tree.tag_configure(TAG_LONG, background='#ffe0b2')
        tree.tag_configure(TAG_SEARCH, background='#c8e6c9')
        tree.tag_configure(TAG_SPELL, background='#f5c6cb')
        tree.tag_configure(TAG_CAPS, background='#d7c4f2')    # lavender — ALL CAPS words
        # ⭐ Ported from the OCR review pane 2026-09-20, Tony's ask: "These
        # highlights/Flags would be just as beneficial in the subtitle editor
        # editing a standard .srt as they are in the OCR window."
        # ⚠️ NOT the OCR pane's colours. That pane uses teal #7fd8c8 for colon
        # and pink #f7b8c8 for a mid-word capital, but this tree already carries
        # TAG_HI #cce5ff (blue) and TAG_SPELL #f5c6cb (pink) — reusing them here
        # would put two different meanings on one colour. Chosen against THIS
        # tree's seven existing tags, light enough for black text (the readability
        # rule, see the OCR pane's palette note).
        tree.tag_configure(TAG_MIDCAP, background='#f7b8c8')   # a capital inside a word
        tree.tag_configure(TAG_COLON, background='#7fd8c8')    # speaker label / mid-line colon
        # ⛔ MUSIC IS DELIBERATELY ABSENT. Tony, 2026-09-20: "I want to keep the
        # music notes highlight just like it is. No changes to it." In this tree
        # a ♪ cue is caught by _classify_cue's HI rule and painted TAG_HI, the
        # same blue as [SIGHS] and (laughing). Arthur proposed splitting music
        # out into its own tag — he declined; he has built a working procedure
        # around the current behaviour. ⛔ Do not add a music tag here and do not
        # touch _classify_cue's ♪ handling.

        # Mousewheel scrolling
        def on_tree_mousewheel(event):
            tree.yview_scroll(int(-1 * (event.delta / 120)), 'units')
            return 'break'

        def on_tree_scroll_up(event):
            tree.yview_scroll(-3, 'units')
            return 'break'

        def on_tree_scroll_down(event):
            tree.yview_scroll(3, 'units')
            return 'break'

        tree.bind('<MouseWheel>', on_tree_mousewheel)
        tree.bind('<Button-4>', on_tree_scroll_up)
        tree.bind('<Button-5>', on_tree_scroll_down)

        # ── Inline edit on double-click ──
        edit_entry = None

        def on_double_click(event):
            nonlocal edit_entry, cues
            item = tree.identify_row(event.y)
            col = tree.identify_column(event.x)
            if not item or col != '#3':
                return
            bbox = tree.bbox(item, col)
            if not bbox:
                return
            x, y, w, h = bbox
            idx = int(item)

            if edit_entry:
                edit_entry.destroy()

            push_undo()
            edit_entry = tk.Text(tree_frame, wrap='word', height=3)
            edit_entry.place(x=x, y=y, width=w, height=max(h, 60))
            edit_entry.insert('1.0', cues[idx]['text'])
            edit_entry.focus_set()
            edit_entry.tag_configure('sel', background='#4a90d9')
            # Paste must REPLACE the selection here. tk.Text does not do that on
            # its own — it inserts at the cursor and leaves the selected text in
            # place. See paste_over_selection(). (Tony, 2026-08-07)
            edit_entry.bind('<<Paste>>', paste_over_selection)

            def save_edit(e=None):
                nonlocal edit_entry
                new_text = edit_entry.get('1.0', 'end-1c').strip()
                if new_text:
                    cues[idx]['text'] = new_text
                    display = new_text.replace('\n', ' \\n ')
                    tree.set(item, 'text', display)
                    orig_text = original_cues[idx]['text'] if idx < len(original_cues) else None
                    ctags = _classify_cue(cues[idx], orig_text)
                    # ⚠️ MUST MATCH refresh_tree's PRIORITY CHAIN. This one used
                    # to check only (MODIFIED, HI, TAGS, LONG) — so editing a cue
                    # stripped its SPELL or CAPS highlight even when the row still
                    # qualified, and it came back the moment anything triggered a
                    # full refresh. A highlight that disappears on edit and
                    # reappears later reads as a flaky feature, not a stale cache.
                    # SEARCH is deliberately absent: the edit path has no access to
                    # the live search set, and a stale green row would be worse
                    # than none.
                    # ⚠️ 2026-09-20: midcap and colon added in BOTH places in the
                    # same commit, and the Note column written here too. This is
                    # the exact divergence the paragraph above records happening
                    # once already — two copies of one chain is the defect, and
                    # until they are merged the only defence is changing them
                    # together.
                    _caps_idx, _caps_det = (
                        scan_allcaps_words(cues, _known_caps())
                        if caps_highlight_on[0] else (set(), {}))
                    _midcap = cue_midword_capital(cues[idx])
                    if _midcap:
                        row_tag = TAG_MIDCAP
                    elif idx in spell_error_indices:
                        row_tag = TAG_SPELL
                    elif idx in _caps_idx:
                        row_tag = TAG_CAPS
                    elif cue_has_colon(cues[idx]):
                        row_tag = TAG_COLON
                    elif TAG_MODIFIED in ctags:
                        row_tag = TAG_MODIFIED
                    elif TAG_HI in ctags:
                        row_tag = TAG_HI
                    elif TAG_TAGS in ctags:
                        row_tag = TAG_TAGS
                    elif TAG_LONG in ctags:
                        row_tag = TAG_LONG
                    else:
                        row_tag = ''
                    # ⚠️ The Note must be rewritten too. Leaving it stale would
                    # be worse than not having it — an edit that fixes `beheves`
                    # would clear the pink row but leave "sp: beheves" sitting
                    # in the column, and a marker that contradicts the text is a
                    # bug that looks like the detector being wrong.
                    tree.set(item, 'note',
                             _row_note(idx, cues[idx], ctags, _caps_det, _midcap))
                    tree.item(item, tags=(row_tag,) if row_tag else ())
                else:
                    del cues[idx]
                    refresh_tree(cues)
                edit_entry.destroy()
                edit_entry = None
                # ⭐ Tony, 2026-10-04: after a manual name fix the highlight stayed
                # on the OLD scan until he toggled Highlight Spelling off and on.
                # The row patch above tests `idx in spell_error_indices` — a set
                # nothing on this path ever rescans — so a cue he just fixed
                # stayed pink and a typo he just typed never lit. (Unlike the OCR
                # pane, this scan is per-cue; the stale SET is the whole bug.)
                # So when spelling is on, do the full rebuild — it rescans at the
                # chokepoint — and put him back exactly where he was: same
                # scroll, same cue selected.
                if new_text and spell_scanned[0]:
                    _yv = tree.yview()[0]
                    refresh_tree(cues)
                    tree.yview_moveto(_yv)
                    if tree.exists(item):
                        tree.selection_set(item)
                        tree.focus(item)
                _rebuild_stats()

            def cancel_edit(e=None):
                nonlocal edit_entry
                if edit_entry:
                    edit_entry.destroy()
                    edit_entry = None
                    if undo_stack:
                        undo_stack.pop()

            edit_entry.bind('<Escape>', cancel_edit)
            edit_entry.bind('<Control-Return>', save_edit)
            edit_entry.bind('<Tab>', save_edit)

            # Right-click context menu for copy/paste
            edit_ctx = tk.Menu(edit_entry, tearoff=0)

            def _edit_action(action):
                """Perform an edit action and refocus the edit widget."""
                if not edit_entry:
                    return
                if action == 'cut':
                    edit_entry.event_generate('<<Cut>>')
                elif action == 'copy':
                    edit_entry.event_generate('<<Copy>>')
                elif action == 'paste':
                    edit_entry.event_generate('<<Paste>>')
                elif action == 'select_all':
                    edit_entry.tag_add('sel', '1.0', 'end')
                    edit_entry.mark_set('insert', 'end')
                edit_entry.focus_force()

            edit_ctx.add_command(label="Cut", command=lambda: _edit_action('cut'))
            edit_ctx.add_command(label="Copy", command=lambda: _edit_action('copy'))
            edit_ctx.add_command(label="Paste", command=lambda: _edit_action('paste'))
            edit_ctx.add_separator()
            edit_ctx.add_command(label="Select All",
                                command=lambda: _edit_action('select_all'))
            edit_ctx.add_separator()

            # ── Formatting: italic / bold / underline ────────────────────────
            # Tony, 2026-08-10: *"There should be a way to edit the text for
            # italics, bold, etc."* The editor could already STRIP tags (the
            # "Remove Tags" filter) but never add them — you could take
            # formatting away and never put it back.
            #
            # Everything normalises to SRT on save (.ass/.vtt are converted on
            # load, and _vtt_to_srt deliberately keeps <i>/<b>/<u>), so these are
            # the correct tags — no ASS {\i1} variant to handle.
            #
            # ⚠️ TOGGLES, and works on the WHOLE CUE when nothing is selected.
            # Both matter: subtitle italics are usually a whole line (narration,
            # off-screen voice, song lyrics) but occasionally one word. Requiring
            # a selection would mean selecting the entire cue for the common case.
            def _toggle_format(tag):
                """Wrap the selection (or whole cue) in <tag>, or unwrap it."""
                if not edit_entry:
                    return
                try:
                    if edit_entry.tag_ranges('sel'):
                        start, end = 'sel.first', 'sel.last'
                    else:
                        start, end = '1.0', 'end-1c'
                    # ⚠️ RESOLVE TO ABSOLUTE INDICES BEFORE TOUCHING THE TEXT.
                    # 'sel.first'/'sel.last' are LIVE expressions, not positions.
                    # delete() removes the selection, so the very next
                    # insert('sel.first', …) raises "text doesn't contain any
                    # characters tagged with sel" — and the text is already gone.
                    # Shipped exactly that way in 3.19.0; Tony hit it within ten
                    # minutes: *"it deletes the text completely instead of
                    # changing it."* index() freezes them to 'line.col' first.
                    start = edit_entry.index(start)
                    end = edit_entry.index(end)
                    raw = edit_entry.get(start, end)
                except Exception:
                    return
                if not raw.strip():
                    return
                new = toggle_srt_tag(raw, tag)
                if new == raw:
                    return
                try:
                    push_undo()
                    edit_entry.delete(start, end)
                    edit_entry.insert(start, new)
                    # Keep the affected span selected so the shortcut can be
                    # pressed again to toggle back off, or another tag added.
                    edit_entry.tag_remove('sel', '1.0', 'end')
                    edit_entry.tag_add('sel', start,
                                       f'{start}+{len(new)}c')
                    edit_entry.focus_force()
                except Exception as _e:
                    # ⚠️ NEVER swallow silently here. A bare `except: pass` is
                    # what turned the bug above into "the text just disappears"
                    # instead of a visible error.
                    import sys as _s
                    _s.stderr.write(f"[Docflix/SubEditor] format {tag} failed: "
                                    f"{_e!r}\n")
                    _s.stderr.flush()

            edit_ctx.add_command(label="Italic          Ctrl+I",
                                 command=lambda: _toggle_format('i'))
            edit_ctx.add_command(label="Bold            Ctrl+B",
                                 command=lambda: _toggle_format('b'))
            edit_ctx.add_command(label="Underline       Ctrl+U",
                                 command=lambda: _toggle_format('u'))
            edit_ctx.add_separator()

            # ⚠️ `return 'break'` is load-bearing: tk.Text binds Ctrl+B/I/U to its
            # own cursor-movement defaults, which would fire IN ADDITION to ours
            # and move the insert point out from under the edit.
            for _k, _t in (('i', 'i'), ('I', 'i'), ('b', 'b'), ('B', 'b'),
                           ('u', 'u'), ('U', 'u')):
                edit_entry.bind(f'<Control-{_k}>',
                                lambda e, t=_t: (_toggle_format(t), 'break')[1])

            # ── Add to Temp Names, straight off the selection ────────────────
            # Tony, 2026-08-07: *"add the ability to add it to the temp name file
            # by selecting the name then right click --> add to temp name file."*
            #
            # Better than the dialog I built first, and the reason is instructive:
            # he went looking for this in the SPELL CHECKER because that is where
            # we had been working, not in Fix ALL CAPS where I had put it. A name
            # like Grace is never flagged (it is a dictionary word), so there is
            # no error to click — the only way in was to know which dialog it
            # lived in and type her name again. Selecting the word you can already
            # see removes both the hunting and the typing.
            def _selected_name():
                """The selected text, trimmed to something name-shaped. '' if none."""
                if not edit_entry:
                    return ''
                try:
                    if not edit_entry.tag_ranges('sel'):
                        return ''
                    raw = edit_entry.get('sel.first', 'sel.last')
                except Exception:
                    return ''
                # Trim surrounding punctuation/space but keep internal spaces and
                # apostrophes — filter_fix_caps handles multi-word entries, so
                # "Van Helsing" and "O'Brien" both need to survive intact.
                word = raw.strip().strip('.,!?;:"“”()[]-—…').strip()
                return _name_case(word)

            def _add_selection_to_temp():
                word = _selected_name()
                if not word:
                    return
                existing = [w.lower()
                            for w in temp_cap_words + app.custom_cap_words]
                if word.lower() not in existing:
                    temp_cap_words.append(word)
                if edit_entry:
                    edit_entry.focus_force()

            edit_ctx.add_command(label="Add to Temp Names",
                                 command=_add_selection_to_temp)
            _TEMP_ITEM = edit_ctx.index('end')      # remembered so the label can
            #                                          be rewritten per popup

            _edit_ctx_open = [False]

            def show_edit_ctx(event):
                _edit_ctx_open[0] = True
                # Name the word on the menu item, and disable it when there is
                # nothing selected — same contract as the spell dialog's Add
                # buttons: never offer an action without saying what it acts on.
                word = _selected_name()
                if word:
                    shown = word if len(word) <= 18 else word[:17] + '…'
                    already = word.lower() in [
                        w.lower() for w in temp_cap_words + app.custom_cap_words]
                    edit_ctx.entryconfigure(
                        _TEMP_ITEM,
                        label=(f'Already a known name: "{shown}"' if already
                               else f'Add "{shown}" to Temp Names'),
                        state=('disabled' if already else 'normal'))
                else:
                    edit_ctx.entryconfigure(
                        _TEMP_ITEM,
                        label="Add to Temp Names  (select a name first)",
                        state='disabled')
                def on_menu_close():
                    _edit_ctx_open[0] = False
                    if edit_entry:
                        edit_entry.focus_force()
                edit_ctx.tk_popup(event.x_root, event.y_root)
                # tk_popup is blocking on some platforms; schedule cleanup
                edit_entry.after(50, on_menu_close)
                return 'break'
            edit_entry.bind('<Button-3>', show_edit_ctx)

            def on_focus_out(e):
                if not edit_entry:
                    return
                # Wait for context menu interactions to complete
                def deferred_save():
                    if not edit_entry:
                        return
                    if _edit_ctx_open[0]:
                        # Menu still active, check again later
                        edit_entry.after(200, deferred_save)
                        return
                    try:
                        if edit_entry.focus_get() == edit_entry:
                            return  # focus came back, don't save
                    except Exception:
                        pass
                    save_edit()
                edit_entry.after(300, deferred_save)
            edit_entry.bind('<FocusOut>', on_focus_out)

        tree.bind('<Double-1>', on_double_click)

        # ── Right-click context menu ──
        ctx_menu = tk.Menu(editor, tearoff=0)
        def insert_cue(position):
            """Insert a blank cue above or below the selected cue."""
            nonlocal cues
            selected = tree.selection()
            if not selected:
                return
            idx = int(selected[0])
            ref = cues[idx]

            if position == 'above':
                # Place the new cue just before the selected one
                ref_start_ms = srt_ts_to_ms(ref['start'])
                new_end_ms = max(ref_start_ms - 1, 0)
                new_start_ms = max(new_end_ms - 2000, 0)
                insert_idx = idx
            else:
                # Place the new cue just after the selected one
                ref_end_ms = srt_ts_to_ms(ref['end'])
                new_start_ms = ref_end_ms + 1
                new_end_ms = new_start_ms + 2000
                insert_idx = idx + 1

            push_undo()
            new_cue = {
                'index': 0,
                'start': ms_to_srt_ts(new_start_ms),
                'end': ms_to_srt_ts(new_end_ms),
                'text': ' ',
            }
            cues.insert(insert_idx, new_cue)
            refresh_tree(cues)
            # Select the new cue and scroll to it
            tree.see(str(insert_idx))
            tree.selection_set(str(insert_idx))

        ctx_menu.add_command(label="✂ Split cue", command=split_selected)
        ctx_menu.add_command(label="⊕ Join selected cues", command=join_selected)
        ctx_menu.add_separator()
        # ── Formatting across the whole selection (Tony, 2026-08-10) ──
        # The per-cue version lives in the double-click editor; this is the
        # batch one, for a scene of narration or a song where every line is
        # italic. Same shortcuts, so the muscle memory carries over.
        ctx_menu.add_command(label="𝘐  Italic selected        Ctrl+I",
                             command=lambda: format_selected('i'))
        ctx_menu.add_command(label="𝗕  Bold selected          Ctrl+B",
                             command=lambda: format_selected('b'))
        ctx_menu.add_command(label="U̲  Underline selected     Ctrl+U",
                             command=lambda: format_selected('u'))
        ctx_menu.add_separator()
        ctx_menu.add_command(label="⤒ Insert line above", command=lambda: insert_cue('above'))
        ctx_menu.add_command(label="⤓ Insert line below", command=lambda: insert_cue('below'))
        ctx_menu.add_separator()
        ctx_menu.add_command(label="🗑 Delete selected", command=delete_selected)

        # How many dictionary entries were prepended to ctx_menu last time it
        # opened. ⚠️ ctx_menu is built ONCE and reused, so a per-row block has
        # to be removed before the next one goes in — otherwise the menu grows
        # by a few items on every right-click until it runs off the screen.
        _ctx_dynamic = [0]

        def _teach_from_tree(word, as_name):
            """Teach the dictionary from the editor tree, then repaint.

            ⚠️ Same add_user_word() the Spell Check dialog and the OCR review
            pane use — three doors, one rule. See add_user_word().
            """
            try:
                add_user_word(app, word, as_name)
            except Exception:
                pass            # advisory feature; never lose the edit session
            refresh_tree(cues)

        def _ignore_from_tree(word):
            """Stop flagging *word* in this file. Nothing is saved anywhere.

            ⚠️ Into BOTH sets: NASA is flagged by the spell scan and the caps
            scan, and clearing one would leave the row lit, reading as a broken
            menu item.
            """
            ignored_caps.add(word)
            ignored_spell.add(word.lower())
            refresh_tree(cues)

        def _apply_fix_from_tree(idx, bad, good):
            """Change one word in one cue, from the editor's right-click menu.

            ⭐ Tony, 2026-10-01: *"We should have #2 in the subtitle editor as
            well as the OCR preview."* The editor already COMPUTED the
            correction — `spell_name_fixes` holds the (bad, good) pairs and the
            Note column has been printing `name: Hirst` all along — but there
            was no way to act on it without retyping the word by hand.

            ⚠️ Substitution goes through the SHARED module-level
            apply_word_fix(), the same one the OCR review pane uses. Two panes,
            one rule — the mistake add_user_word() documents is writing them
            separately and letting them drift.

            ⚠️ refresh_tree() re-runs rescan_spell_state when a scan is live, so
            the flag clears itself; no second repaint path needed.
            """
            if not (0 <= idx < len(cues)):
                return
            new, why = apply_word_fix(cues[idx].get('text') or '', bad, good)
            if why:
                try:
                    app.add_log(f"Change skipped — {why}", 'WARNING')
                except Exception:
                    pass
                return
            push_undo()                      # the editor's own undo stack
            cues[idx]['text'] = new
            refresh_tree(cues)

        def _apply_fix_all_from_tree(bad, good):
            """Apply one named change to every cue in the editor. One undo.

            ⭐ Tony, 2026-10-02 — same ask as the OCR pane, same reasoning:
            he names the substitution, the menu shows the count, and the whole
            batch undoes as a unit.
            """
            # ⚠️⚠️ COUNT FIRST, THEN SNAPSHOT, THEN MUTATE — in that order.
            # push_undo() copies the CURRENT cues, so calling it after the loop
            # would snapshot the already-changed text and undo would restore
            # nothing. And calling it before knowing whether anything matches
            # would push a useless entry onto his undo stack.
            if not count_cues_with_word(cues, bad):
                try:
                    app.add_log(f'"{bad}" not found', 'WARNING')
                except Exception:
                    pass
                return
            push_undo()                       # one entry for the whole batch
            changed = 0
            for c in cues:
                new_text, why = apply_word_fix(c.get('text') or '', bad, good)
                if why:
                    continue
                c['text'] = new_text
                changed += 1
            refresh_tree(cues)
            try:
                app.add_log(f'Changed "{bad}" to "{good}" in {changed} cues', 'INFO')
            except Exception:
                pass

        def show_context_menu(event):
            item = tree.identify_row(event.y)
            if item and item not in tree.selection():
                tree.selection_set(item)

            for _ in range(_ctx_dynamic[0]):
                ctx_menu.delete(0)
            _ctx_dynamic[0] = 0

            # ⭐ Tony, 2026-09-20: the dictionary was reachable only from the
            # Spell Check dialog, so while EDITING a .srt there was no way to
            # say "that word is fine" — the same dead end the OCR pane had.
            try:
                idx = int(item) if item else None
            except (TypeError, ValueError):
                idx = None
            if idx is not None and 0 <= idx < len(cues):
                cue = cues[idx]
                entries = []
                # ⭐ The correction FIRST — it is the thing he most often wants,
                # and the label names both words, which is what makes applying
                # it consent rather than the pane editing his text unasked.
                # ⚠️ Only wrong-case names have a KNOWN single right answer
                # here. A misspelling needs candidate generation, which the
                # highlight scan deliberately skips — that is the Spell Check
                # dialog's job and it already applies corrections.
                _fix_entries = []
                for _b, _g in (spell_name_fixes.get(idx) or [])[:4]:
                    if _b != _g:
                        _fix_entries.append((f'Change  "{_b}"  →  "{_g}"', _b, _g, False))
                        # ⭐ "…in all N cues" directly beneath, with the COUNT —
                        # only when it would do more than the single-cue entry.
                        _n = count_cues_with_word(cues, _b)
                        if _n > 1:
                            _fix_entries.append(
                                (f'      …in all {_n} cues', _b, _g, True))
                for w in (spell_error_words.get(idx) or [])[:4]:
                    entries.append((f'Add "{w}" to dictionary', w, False))
                    entries.append((f'Add "{w}" as a name', w, True))
                    entries.append((f'Ignore "{w}" in this file', w, None))
                caps_now = scan_allcaps_words([cue], _known_caps())[1].get(0) or ()
                for w in sorted(caps_now):
                    entries.append((f'"{w}" is correct — stop flagging it',
                                    w, True))
                    # ⚠️ NASA is flagged by BOTH scans, so offer its Ignore once.
                    if w not in (spell_error_words.get(idx) or [])[:4]:
                        entries.append((f'Ignore "{w}" in this file', w, None))
                if entries or _fix_entries:
                    # ⚠️ Inserted in REVERSE at index 0, so the visible order
                    # matches `entries`. insert_command(0, ...) puts each new
                    # item above the last one.
                    ctx_menu.insert_separator(0)
                    _ctx_dynamic[0] = 1
                    for label, w, how in reversed(entries):
                        ctx_menu.insert_command(
                            0, label=label,
                            command=(lambda w=w: _ignore_from_tree(w))
                            if how is None else
                            (lambda w=w, n=how: _teach_from_tree(w, n)))
                        _ctx_dynamic[0] += 1
                    # ⚠️ Added LAST so they end up ABOVE the teach entries —
                    # same reverse-insert trick, one level out.
                    for label, _b, _g, _all in reversed(_fix_entries):
                        ctx_menu.insert_command(
                            0, label=label,
                            command=(lambda b=_b, g=_g: _apply_fix_all_from_tree(b, g))
                            if _all else
                            (lambda i=idx, b=_b, g=_g: _apply_fix_from_tree(i, b, g)))
                        _ctx_dynamic[0] += 1

            ctx_menu.tk_popup(event.x_root, event.y_root)

        tree.bind('<Button-3>', show_context_menu)

        # ⚠️ 'break' so ttk.Treeview's own Control-key defaults don't also fire.
        # These are bound on the TREE; the identical shortcuts inside the
        # double-click edit widget are bound on that widget and take precedence
        # while it has focus, so one cue vs many is decided by where you are.
        for _k, _t in (('i', 'i'), ('I', 'i'), ('b', 'b'), ('B', 'b'),
                       ('u', 'u'), ('U', 'u')):
            tree.bind(f'<Control-{_k}>',
                      lambda e, t=_t: (format_selected(t), 'break')[1])

        # ── Waveform Timeline ──
        timeline_frame = ttk.Frame(paned)
        timeline_visible = [False]

        def _on_timeline_cue_modified(cue_idx, new_start_ms, new_end_ms):
            """Called when a cue is dragged on the timeline."""
            if cue_idx < len(cues):
                cues[cue_idx]['start'] = ms_to_srt_ts(int(new_start_ms))
                cues[cue_idx]['end'] = ms_to_srt_ts(int(new_end_ms))
                refresh_tree(cues)

        def _on_timeline_selection(cue_idx):
            """Called when a cue is clicked on the timeline."""
            iid = str(cue_idx)
            if tree.exists(iid):
                tree.selection_set(iid)
                tree.see(iid)
                tree.focus(iid)

        timeline = WaveformTimeline(
            timeline_frame,
            cues_fn=lambda: cues,
            on_cue_modified=_on_timeline_cue_modified,
            on_selection_changed=_on_timeline_selection,
            push_undo=push_undo,
            log_fn=app.add_log,
            video_frame=video_embed_frame,
            # mpv draws into video_embed_frame; the placeholder has to get out
            # of the way at that exact moment, and only the timeline knows when
            # playback actually starts.
            on_video_start=lambda: _video_placeholder.place_forget(),
        )
        timeline.pack(fill='both', expand=True)

        # Tree → Timeline selection sync
        def _on_tree_select(event):
            sel = tree.selection()
            if sel:
                try:
                    idx = int(sel[0])
                    timeline.select_cue(idx)
                    # Don't scroll during drag — it shifts coordinates
                    if not timeline._drag:
                        timeline.scroll_to_cue(idx)
                        # ...and take the video with it. Panning the view
                        # without moving the playback position meant the
                        # picture stayed where it was and you had to click the
                        # waveform to catch it up — aiming by hand at a
                        # timestamp the editor already knew. Also inside the
                        # drag guard: seeking mid-drag fights the drag.
                        timeline.seek_to_cue(idx)
                except (ValueError, IndexError):
                    pass

        tree.bind('<<TreeviewSelect>>', _on_tree_select)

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

        # Build paned layout: top_paned (video | tree) in vertical paned with timeline
        top_paned.add(tree_frame, stretch='always')
        paned.add(top_paned, stretch='always')

        def _show_video():
            if not video_visible[0]:
                top_paned.add(video_panel, before=tree_frame, stretch='never',
                              width=360)
                video_visible[0] = True

        def _hide_video():
            if video_visible[0]:
                top_paned.forget(video_panel)
                video_visible[0] = False

        def _show_timeline():
            if not timeline_visible[0]:
                paned.add(timeline_frame, stretch='always')
                # Set initial sash position: 65% top, 35% timeline
                paned.update_idletasks()
                total_h = paned.winfo_height()
                if total_h > 100:
                    paned.sash_place(0, 0, int(total_h * 0.65))
                timeline_visible[0] = True

        def _hide_timeline():
            if timeline_visible[0]:
                paned.forget(timeline_frame)
                timeline_visible[0] = False

        def _toggle_timeline():
            if timeline_visible[0]:
                _hide_timeline()
            else:
                _show_timeline()

        def _set_video_note(text):
            """Put a message in the (otherwise black) video pane."""
            _video_placeholder.configure(text=text)
            _video_placeholder.place(relx=0.5, rely=0.5, anchor='center')

        def _load_waveform_for_video(video_path):
            """Load waveform from video, show the timeline and video panel.

            ⚠️ THE PANE IS BLACK UNTIL YOU PRESS PLAY, AND THAT IS BY DESIGN —
            mpv is only launched from the timeline's play button. This used to
            call _video_placeholder.place_forget() here, which DELETED the one
            line of text explaining that, so clicking "Load Waveform" replaced a
            helpful hint with an empty black rectangle. Combined with the ~7s
            ffmpeg extraction (measured: 6.9s for a 43-minute episode) the whole
            thing was indistinguishable from broken, and Tony reasonably
            concluded it had failed and dragged the video in by hand.
            Nothing was wrong. It just never said so. (2026-08-07)
            """
            if not video_path or not os.path.isfile(video_path):
                return
            _show_video()
            _show_timeline()
            # ⚠️ COMPARE THE PATH, NOT `is_loaded`. Guarding on is_loaded meant
            # the first video won for the life of the editor — open a second
            # subtitle and you kept the first episode's audio under the new
            # cues, silently. Tony hit this one for real.
            if timeline.current_video == video_path:
                return
            name = os.path.basename(video_path)
            _set_video_note(f"⏳ Extracting audio…\n\n{name}\n\n"
                            f"a few seconds for a full episode")

            def _done(ok):
                if ok:
                    _set_video_note(f"▶  Press Play on the timeline\n"
                                    f"to start video\n\n{name}")
                else:
                    _set_video_note(f"⚠ Could not read audio from\n\n{name}\n\n"
                                    f"See the log for details.")
            timeline.load_audio(video_path, done_callback=_done)

        def _follow_waveform_to_subtitle():
            """Point an already-open waveform at the newly loaded subtitle.

            Tony, 2026-08-07: *"I had the waveform up and working but when I
            changed the subtitle it didn't drop the video file and load the new
            one."* Only runs when a waveform is already showing — opening a
            subtitle never starts a 7-second extraction you did not ask for.

            ⚠️ WHEN THE VIDEO CANNOT BE FOUND, SAY SO INSTEAD OF LEAVING IT.
            Silently keeping the previous episode's audio under new cues is the
            precise failure this whole change exists to remove, and it would be
            worse here than before — the waveform would look freshly loaded.
            """
            try:
                if not timeline_visible[0] or not timeline.is_loaded:
                    return
            except NameError:          # window still being built
                return
            vpath = _find_video_for_subtitle()
            if vpath == timeline.current_video:
                return
            if vpath:
                _load_waveform_for_video(vpath)
            else:
                stale = os.path.basename(timeline.current_video or '?')
                _set_video_note(
                    f"⚠ No video found for this subtitle.\n\n"
                    f"The waveform below is still\n{stale}\n\n"
                    f"Use View → Load Waveform to pick the right file.")

        # ── Status bar ──
        status_frame = ttk.Frame(content_frame, padding=(10, 6, 10, 6))
        status_frame.pack(fill='x')

        stats_label = ttk.Label(status_frame, text="0 entries")
        stats_label.pack(side='left')

        saved_label = ttk.Label(status_frame, text="", foreground='green')
        saved_label.pack(side='left', padx=(10, 0))

        def _flash_saved(msg="✓ Saved"):
            saved_label.configure(text=msg)
            editor.after(3000, lambda: saved_label.configure(text=""))

        ttk.Button(status_frame, text="💾 Save", command=do_save_file).pack(side='right', padx=(4, 0))
        ttk.Button(status_frame, text="📤 Export SRT", command=do_export).pack(side='right', padx=4)
        ttk.Button(status_frame, text="🗑 Delete", command=delete_selected).pack(side='right', padx=4)

        # ── Refresh tree function ──
        def _row_note(i, cue, ctags, caps_detail, midcap_word):
            """Build the Note column text for one row.

            ⚠️⚠️ EVERY SIGNAL THAT CAN LOSE THE BACKGROUND MUST APPEAR HERE.
            That is the contract the Note column exists to keep — the tree
            paints one colour and the priority chain picks one winner, so a
            signal missing from this function is a signal that silently
            disappears whenever a rarer one shares its row. If you add a tag to
            the chain, add it here in the same commit.

            Ordered rarest-first so the most informative marker reads first.

            ⛔ MUSIC IS NOT LISTED, deliberately. In this tree a ♪ cue is caught
            by _classify_cue's HI rule and shows as TAG_HI; Tony asked for that
            to stay exactly as it is (2026-09-20). It never loses its colour to
            anything above it that it does not also deserve, so it needs no
            fallback marker here.
            """
            parts = []
            if midcap_word:
                parts.append(f'cap: {midcap_word}')
            if i in spell_error_indices:
                words = spell_error_words.get(i) or []
                # ⭐ A wrong-case name gets its OWN marker, and it names the
                # correction rather than the fault: `name: Hirst`, not
                # `sp: hirst`. Unlike a misspelling there is exactly one right
                # answer and it is already in the name list, so the Note can
                # just say it. Calling it `sp:` would be actively misleading —
                # the word is spelled perfectly.
                fixes = spell_name_fixes.get(i) or []
                if words:
                    parts.append(f'sp: {words[0]}')
                if fixes:
                    parts.append(f'name: {fixes[0][1]}')
                if not words and not fixes:
                    # The INTERACTIVE dialog marks rows without recording the
                    # word — fall back to a bare marker rather than assuming.
                    parts.append('sp')
            if caps_detail.get(i):
                parts.append('CAPS')
            if cue_has_colon(cue):
                parts.append(':')
            if TAG_MODIFIED in ctags:
                parts.append('edited')
            return ' · '.join(parts)

        def refresh_tree(new_cues, search_indices=None):
            nonlocal cues
            cues = new_cues
            tree.delete(*tree.get_children())
            search_set = set(search_indices or [])
            # Re-scan for ALL CAPS on every rebuild while the mode is on, so the
            # highlighting survives deletes, edits, undo and filtering.
            caps_scan = (scan_allcaps_words(cues, _known_caps())
                         if caps_highlight_on[0] else (set(), {}))
            caps_set, caps_detail = caps_scan
            # ⭐⭐ AND THE SAME FOR SPELLING — added 2026-09-26. The line above
            # has been doing this since ALL CAPS shipped; spelling scanned once
            # from the menu and cached the answer BY CUE INDEX, so every
            # operation that renumbers cues left the marks pointing at the wrong
            # rows. Tony found it the obvious way: *"if I delete a line, the
            # remaining spelling errors don't move with the new line numbers."*
            #
            # ⛔ Do NOT "fix" this by remapping indices at the delete site. That
            # is the road this bug came down — there are ~16 places that
            # renumber cues (delete, split, join, insert, undo, redo, Reset to
            # Original, apply_filter, fix-caps, Replace All, inline-delete,
            # smart sync) and all but a couple funnel through HERE. One rescan
            # at the chokepoint cannot be forgotten by a site added next year.
            #
            # ⚠️ quiet=True is load-bearing: the scan offers to pip-install
            # pyspellchecker when it is missing, which is fine from a menu and
            # intolerable on every repaint.
            # ⭐ Affordable only because checker_for() caches the SpellChecker —
            # the constructor is ~145 ms, the scan itself ~15 ms. See the
            # measurements above checker_for in spell_checker.py.
            if spell_scanned[0]:
                rescan_spell_state(app, editor, cues, spell_error_indices,
                                   spell_error_words, spell_name_fixes,
                                   temp_cap_words)
                _drop_ignored_spell()
            for i, cue in enumerate(cues):
                display = cue['text'].replace('\n', ' \\n ')
                ts = f"{cue['start']} → {cue['end']}"
                midcap_word = cue_midword_capital(cue)
                if cue['text'] in _orig_texts:
                    orig_text = cue['text']
                else:
                    orig_text = ''
                ctags = _classify_cue(cue, orig_text)
                if i in search_set:
                    ctags.add(TAG_SEARCH)
                # ⚠️⚠️ THE TWO NEW TAGS ARE INSERTED, NOT REORDERED. Every
                # existing relationship in this chain is preserved exactly —
                # SEARCH > SPELL > CAPS > MODIFIED > HI > TAGS > LONG — because
                # each was chosen for a reason (see the CAPS note below) and
                # this is the tool Tony uses most. midcap goes directly under
                # SEARCH because it is by far the rarest and most certain signal
                # here (1 cue in 12,741 measured across 242,084 library cues,
                # and nearly every hit is a real error). colon goes directly
                # above MODIFIED: rarer than an edit, less urgent than a
                # misspelling.
                # ⭐ Losing the background no longer means being invisible —
                # every one of these also writes its Note marker below.
                if TAG_SEARCH in ctags:
                    row_tag = TAG_SEARCH
                elif midcap_word:
                    row_tag = TAG_MIDCAP
                elif i in spell_error_indices:
                    row_tag = TAG_SPELL
                elif i in caps_set:
                    # Above MODIFIED on purpose: once you fix the caps word the
                    # row stops matching and drops to yellow, which is a useful
                    # "done" signal while working through them.
                    row_tag = TAG_CAPS
                elif cue_has_colon(cue):
                    row_tag = TAG_COLON
                elif TAG_MODIFIED in ctags:
                    row_tag = TAG_MODIFIED
                elif TAG_HI in ctags:
                    row_tag = TAG_HI
                elif TAG_TAGS in ctags:
                    row_tag = TAG_TAGS
                elif TAG_LONG in ctags:
                    row_tag = TAG_LONG
                else:
                    row_tag = ''
                tree.insert('', 'end', iid=str(i),
                            values=(i + 1, ts, display,
                                    _row_note(i, cue, ctags, caps_detail,
                                              midcap_word)),
                            tags=(row_tag,) if row_tag else ())
            _rebuild_stats()
            # Refresh waveform timeline cue blocks and live subtitles
            if timeline.is_loaded:
                timeline.refresh()
                timeline.reload_subtitles()

        # Delete key shortcut
        editor.bind('<Delete>', lambda e: None if isinstance(e.widget, tk.Text) else delete_selected())

        # ── Disable menus until a file is loaded ──
        # View is deliberately NOT in this list. Tools/Edit/Timing all act on the
        # loaded cues and are meaningless without them, but every View item works
        # on an empty editor:
        #   Load Waveform...        prompts for a video when there's no subtitle
        #   Show/Hide Timeline      just toggles the pane
        #   Forced Subtitle Editor  its own window, accepts video_path=None
        # And since 3.12.5 the Forced Subtitle Editor is reachable ONLY from here,
        # so greying View out made it unreachable until you loaded an unrelated
        # subtitle first. (2026-08-05)
        def _set_menus_state(state):
            for menu_label in ('Tools', 'Edit', 'Timing'):
                try:
                    idx = menubar.index(menu_label)
                    menubar.entryconfigure(idx, state=state)
                except (tk.TclError, ValueError):
                    pass
            # Disable save/export in File menu (indices 2=Save, 3=Save As, 4=Export)
            for i in (2, 3, 4):
                try:
                    file_menu.entryconfigure(i, state=state)
                except tk.TclError:
                    pass

        _set_menus_state('disabled')

        # ── Cleanup temp files on editor close ──
        def _has_unsaved_changes():
            """Check if cues have been modified since last load/save."""
            if len(cues) != len(original_cues):
                return True
            for c, o in zip(cues, original_cues):
                if (c.get('start') != o.get('start') or
                        c.get('end') != o.get('end') or
                        c.get('text') != o.get('text')):
                    return True
            return False

        def _ok_to_replace_work(doing_what):
            """Ask about unsaved edits. True means the caller may carry on.

            ⚠️ Yes only counts if the save really happened. do_save_file() can
            return without saving (Cancel in the OCR save dialog, a failed
            re-mux), and carrying on then loses the work the user just asked to
            keep. So re-check rather than trust the call.
            """
            if not (cues and _has_unsaved_changes()):
                return True
            result = messagebox.askyesnocancel(
                "Unsaved Changes",
                "You have unsaved changes.\n\n"
                f"Would you like to save before {doing_what}?",
                parent=editor)
            if result is None:
                return False
            if not result:
                return True
            try:
                do_save_file()
            except Exception as e:
                messagebox.showerror("Save Error",
                    f"Failed to save:\n{e}", parent=editor)
                return False
            return not _has_unsaved_changes()

        def on_editor_close():
            if not _ok_to_replace_work("closing"):
                return
            timeline.cleanup()
            if video_source[0] and video_source[0].get('temp_srt'):
                try:
                    os.unlink(video_source[0]['temp_srt'])
                except OSError:
                    pass
            editor.destroy()
            # In standalone mode, quit the entire app
            if getattr(app, '_standalone_mode', False):
                app.root.destroy()

        editor.protocol('WM_DELETE_WINDOW', on_editor_close)

        # ── Why did the editor window go? ────────────────────────────────────
        # ⚠️ THIS EXISTS TO ANSWER ONE QUESTION AND IT IS NOT DECORATIVE.
        # Tony, 2026-08-07: dragging a subtitle in made the editor window
        # *vanish* — twice — with the Suite still running, a 0-byte log, and no
        # exception anywhere. There is exactly ONE editor.destroy() in this file
        # (in on_editor_close above), so either that handler ran or the window
        # died by some route Python never saw. Those need opposite fixes and
        # nothing in the app could tell them apart.
        #
        # `_close_ran` distinguishes them. Next time it happens, the log says:
        #   "closed via on_editor_close"  -> something delivered a close. Find
        #                                    what: WM, File>Close, stray event.
        #   "destroyed WITHOUT ..."       -> the window went down below Python.
        #                                    Look at tkdnd / X, and check for a
        #                                    faulthandler traceback above.
        # Remove this only once the cause is known and fixed.
        _close_ran = [False]
        _orig_close = on_editor_close

        def on_editor_close():                      # noqa: F811  (wraps above)
            _close_ran[0] = True
            # ⚠️ Unregister the window's Log panel FIRST. Everything from here
            # on is teardown, and teardown is exactly when _trace has to keep
            # working — writing into a widget that is being destroyed is the
            # failure its own docstring warns about. Clearing the holder drops
            # _trace back to stderr, which reaches the log file and survives.
            _editor_log[0] = None
            _trace("close handler invoked")
            return _orig_close()

        editor.protocol('WM_DELETE_WINDOW', on_editor_close)

        def _on_editor_destroy(event):
            # <Destroy> fires for every child widget too; only the Toplevel
            # itself is the event we care about.
            if event.widget is not editor:
                return
            if _close_ran[0]:
                _trace("window closed via on_editor_close (normal)")
            else:
                _trace("*** WINDOW DESTROYED WITHOUT THE CLOSE HANDLER — this "
                       "is the vanishing bug (first seen 2026-08-07). last "
                       f"dropped path: {_last_drop[0]!r} ***", 'ERROR')

        editor.bind('<Destroy>', _on_editor_destroy)

        # Auto-open file passed via command line (e.g. "Open with" from file manager)
        _start_path = getattr(app, '_open_file_on_start', None)
        if _start_path and os.path.isfile(_start_path):
            def _auto_open():
                _remember_dir(_start_path)
                ext = Path(_start_path).suffix.lower()
                if ext in VIDEO_EXTENSIONS:
                    load_video_subtitle(_start_path)
                else:
                    load_file(_start_path)
            editor.after(100, _auto_open)
            app._open_file_on_start = None  # only open once

        # Direct entry: opened with a specific subtitle to edit — the path the
        # double-click→edit callers will use once redirected here (Stage 2). Reuses
        # editor 1's own loaders; purely additive — a no-op when no params are passed.
        # (auto_stream is accepted for caller-signature compatibility; the loader's
        #  own picker handles multi-stream selection.)
        if auto_external and os.path.isfile(auto_external):
            editor.after(120, lambda p=auto_external: load_file(p))
        elif auto_video and os.path.isfile(auto_video):
            editor.after(120, lambda p=auto_video: load_video_subtitle(p))

        if not getattr(app, '_standalone_mode', False):
            editor.wait_window()

    # ── Media Processor ──────────────────────────────────────────────────────





def main():
    """Launch Subtitle Editor as a standalone application.
    Accepts an optional file path as a command-line argument."""
    import sys
    from .standalone import create_standalone_root

    root, app = create_standalone_root(
        title="Docflix Subtitle Editor",
        geometry="900x650",
        minsize=(700, 500),
    )

    # Ensure required attributes exist on standalone context
    if not hasattr(app, "custom_ad_patterns"):
        app.custom_ad_patterns = []
    if not hasattr(app, "custom_replacements"):
        app.custom_replacements = []
    if not hasattr(app, "add_log"):
        app.add_log = lambda msg, level="INFO": None
    if not hasattr(app, "open_batch_filter"):
        from .batch_filter import open_batch_filter as _bf
        app.open_batch_filter = lambda: _bf(app)

    # Capture file argument before opening editor
    open_path = None
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        open_path = os.path.abspath(sys.argv[1])

    app._standalone_mode = True
    app._open_file_on_start = open_path
    root.withdraw()
    open_standalone_subtitle_editor(app)

    root.mainloop()


if __name__ == '__main__':
    main()
