#!/usr/bin/env python3
"""Remove a few promotional / nagging UI elements from the Ente PHOTOS app.

Run it at BUILD TIME in CI on a fresh checkout (the fork stays identical to upstream):

    python3 .github/patches/apply_ui_cleanup_patch.py "$GITHUB_WORKSPACE"

It is independent of apply_cf_token_patch.py (different files, separate step), so one
of them failing after an upstream change never blocks the other.

What it removes
  mobile/apps/photos/lib/ui/settings_page.dart
    - the "Referrals" menu item
    - the AppEngagementSection (the "Rate us" and "Merchandise" entries; it is one
      shared widget from the ente_ui package, so every entry inside it goes)
    - the "Help & support" menu item
  mobile/apps/photos/lib/ui/settings/search/settings_search_registry.dart
    - the settings-search results that open the Help & support page
  mobile/apps/photos/lib/ui/home/status_bar_widget.dart
    - the recurring "Confirm your recovery key" banner

Imports and the now-unused private helpers are left in place on purpose (they only
cause analyzer warnings, while removing them could break the build if upstream uses
them somewhere else).

Nothing is written unless every edit can be applied. If upstream restructured a spot
so an anchor no longer matches, the script fails within seconds (before the long build)
and says which file / element to look at.
"""
import re
import sys
from pathlib import Path

SETTINGS = Path("mobile/apps/photos/lib/ui/settings_page.dart")
STATUS_BAR = Path("mobile/apps/photos/lib/ui/home/status_bar_widget.dart")
SEARCH_REGISTRY = Path("mobile/apps/photos/lib/ui/settings/search/settings_search_registry.dart")
LOCAL_SETTINGS = Path("mobile/apps/photos/lib/settings/local_settings.dart")


def die(msg):
    print(f"::error::{msg}" if _in_ci() else f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def _in_ci():
    import os

    return bool(os.environ.get("GITHUB_ACTIONS"))


def read(path):
    raw = path.read_bytes().decode("utf-8")
    crlf = "\r\n" in raw
    return raw.replace("\r\n", "\n"), crlf


def write(path, text, crlf):
    if crlf:
        text = text.replace("\n", "\r\n")
    path.write_bytes(text.encode("utf-8"))


# ---------------------------------------------------------------------------
# a tiny Dart-aware helper: remove one `Name( ... ),` element from a widget list
# ---------------------------------------------------------------------------
def _skip_string(t, i):
    q = t[i]
    if t.startswith(q * 3, i):
        end = t.find(q * 3, i + 3)
        return len(t) if end < 0 else end + 3
    i += 1
    while i < len(t):
        c = t[i]
        if c == "\\":
            i += 2
            continue
        if c == q:
            return i + 1
        if c == "\n":
            return i
        i += 1
    return i


def _matching_paren(t, open_idx):
    depth = 0
    i = open_idx
    n = len(t)
    while i < n:
        c = t[i]
        if c in "\"'":
            i = _skip_string(t, i)
            continue
        if t.startswith("//", i):
            j = t.find("\n", i)
            i = n if j < 0 else j
            continue
        if t.startswith("/*", i):
            j = t.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def find_calls(t, name, needle, predicate=None):
    """All `name(...)` elements/statements (whole lines, incl. the trailing `,` or `;`)
    whose source contains `needle`. Returns a list of (start, end) spans."""
    spans = []
    for m in re.finditer(r"^[ \t]*" + re.escape(name) + r"\(", t, re.M):
        close = _matching_paren(t, m.end() - 1)
        if close < 0:
            continue
        body = t[m.start() : close + 1]
        if needle not in body or (predicate is not None and not predicate(body)):
            continue
        end = close + 1
        if t[end : end + 1] in (",", ";"):
            end += 1
        nl = t.find("\n", end)
        if nl < 0 or t[end:nl].strip():
            die(f"unexpected code after {name}(... {needle} ...), refusing to edit")
        end = nl + 1
        if t[m.start() : end].count("\n") > 80:
            die(f"{name}(... {needle} ...) spans more than 80 lines, refusing to edit")
        spans.append((m.start(), end))
    return spans


def cut(t, spans):
    for start, end in sorted(spans, reverse=True):
        t = t[:start] + t[end:]
    return t


def remove_element(t, name, needle, drop_spacer):
    """Remove exactly one element; None when there is none."""
    spans = find_calls(t, name, needle)
    if not spans:
        return None
    if len(spans) > 1:
        die(f"{name}(... {needle} ...) matched {len(spans)} times, expected exactly one")
    start, end = spans[0]
    if drop_spacer:
        m = re.match(r"[ \t]*const SizedBox\(height: \d+\),\n", t[end:])
        if m:
            end += m.end()
    return t[:start] + t[end:]


def remove_help_search_items(t):
    """Remove the settings-search results that open the Help & support page.
    Returns (new_text, number_removed)."""
    needle = "HelpSupportPage()"
    removed = 0
    # 1) `items.add(SettingsSearchItem(... HelpSupportPage() ...));` statements
    spans = find_calls(t, "items.add", needle)
    removed += len(spans)
    t = cut(t, spans)
    # 2) `items.addAll([ ... ]);` statements in which EVERY item opens that page
    def all_help(body):
        return body.count("SettingsSearchItem(") == body.count(needle)

    spans = find_calls(t, "items.addAll", needle, predicate=all_help)
    for a, b in spans:
        removed += t[a:b].count(needle)
    t = cut(t, spans)
    # 3) any remaining single item (inside a mixed list)
    spans = find_calls(t, "SettingsSearchItem", needle)
    removed += len(spans)
    t = cut(t, spans)
    return t, removed


def main():
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd()
    settings_path = root / SETTINGS
    status_path = root / STATUS_BAR
    for p in (settings_path, status_path):
        if not p.is_file():
            die(f"{p} not found. Pass the Ente repo root as the first argument.")

    registry_path = root / SEARCH_REGISTRY
    if not registry_path.is_file():
        die(f"{registry_path} not found. Pass the Ente repo root as the first argument.")

    settings, settings_crlf = read(settings_path)
    status, status_crlf = read(status_path)
    registry, registry_crlf = read(registry_path)

    banner_re = re.compile(
        r"^[ \t]*if \(_showVerificationBanner\(\)\) const _RecoveryKeyBanner\(\),\n", re.M
    )

    new_settings = settings
    done, missing = [], []

    for label, name, needle, spacer in (
        ("Referrals menu item", "_buildMenuItem", "context.strings.referrals", False),
        ("Rate us / Merchandise (AppEngagementSection)", "AppEngagementSection", "AppEngagementSection", True),
        ("Help & support menu item", "_buildMenuItem", "context.strings.helpAndSupport", True),
    ):
        out = remove_element(new_settings, name, needle, spacer)
        if out is None:
            missing.append(f"settings_page.dart: {label}")
        else:
            new_settings = out
            done.append(label)

    new_status, n_banner = banner_re.subn("", status)
    if n_banner == 1:
        done.append("Confirm your recovery key banner")
    elif n_banner == 0:
        missing.append("status_bar_widget.dart: recovery key banner line")
    else:
        die("status_bar_widget.dart: banner line matched more than once")

    new_registry, n_search = remove_help_search_items(registry)
    if n_search:
        done.append(f"{n_search} Help & support search results")
    else:
        missing.append("settings_search_registry.dart: Help & support search results")

    if not done:
        print("Nothing to remove: the UI cleanup patch is already applied (or upstream removed these).")
        return
    if missing:
        die(
            "These elements were not found, the patch needs updating: "
            + "; ".join(missing)
            + ". (Found and ready to remove: "
            + ", ".join(done)
            + ".)"
        )

    write(settings_path, new_settings, settings_crlf)
    write(status_path, new_status, status_crlf)
    write(registry_path, new_registry, registry_crlf)

    print("Patched (UI cleanup):")
    print(f"  ~ {SETTINGS}")
    print(f"  ~ {STATUS_BAR}")
    print(f"  ~ {SEARCH_REGISTRY}")
    for d in done:
        print(f"    - removed: {d}")

    # ---- heads-up: other places that still point at the removed screens ----
    notes = [
        "Help & support is gone, and with it the in-app 'Export logs' entry. To get logs "
        "from this build you will need another route (e.g. adb logcat, or build once "
        "without this patch)."
    ]
    ls = root / LOCAL_SETTINGS
    if ls.is_file() and "shouldPromptToRateUs" in ls.read_text(encoding="utf-8", errors="ignore"):
        notes.append(
            "The one-off 'rate us' prompts (e.g. after Free up space) are untouched: "
            "LocalSettings.shouldPromptToRateUs()."
        )
    if notes:
        print("\nNOTE:")
        for n in notes:
            print("  - " + n)
            if _in_ci():
                print("::notice::" + n)


if __name__ == "__main__":
    main()
