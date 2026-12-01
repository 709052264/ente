#!/usr/bin/env python3
"""Patch an Ente Photos checkout so the Android app sends a Cloudflare Access
service token (CF-Access-Client-Id / CF-Access-Client-Secret) to the configured
Ente server, and ONLY to that server's host.

Ente talks to its server through TWO HTTP stacks, so both are patched:
  * Dart  - the Dio instances in NetworkClient (interceptor)
  * Rust  - ente_core::http::Api (used e.g. by the account / login client)

Designed to run at BUILD TIME in CI on a fresh checkout, so the fork itself can
stay byte-identical to upstream (no merge conflicts when you sync):

    python3 .github/patches/apply_cf_token_patch.py "$GITHUB_WORKSPACE"

It can also be run locally to inspect the result (then do NOT commit it):

    python3 apply_cf_token_patch.py [repo_root]

What it changes
  Dart (mobile/apps/photos)
    + lib/core/network/cf_access_store.dart          token storage, Dio interceptor, Rust sync
    + lib/core/network/cf_access_token_section.dart  Client ID / Secret fields
    ~ lib/core/network/network.dart                  interceptor on every `late Dio`, Rust sync
    ~ developer settings page                        token section, scrolling, ping with token
    ~ fdroid/overlay/lib/services/push_service.dart  stubs the debug page needs (if still missing)
    ~ pubspec.yaml                                   flutter_secure_storage if missing
  Rust (rust/)
    ~ crates/core/src/http.rs                        global token + header in Api::request
    + bindings/frb/photos/src/api/cf_access_api.rs   FRB function Dart calls to set the token
    ~ bindings/frb/photos/src/api/mod.rs             registers that module

Safety: the token is never sent to ente.io hosts (so saving it while the app still
points at the production server cannot leak it), and never to any host other than
the configured server.

Nothing is written unless every edit can be applied. If upstream restructured a
spot so an anchor no longer matches, the script fails within seconds (before the
long build) and says which file to look at.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

# ==========================================================================
# New Dart files
# ==========================================================================
STORE_DART = '''import 'dart:async';

import 'package:dio/dio.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:logging/logging.dart';
import 'package:photos/src/rust/api/cf_access_api.dart' as cf_rust;

/// Holds the Cloudflare Access service token (Client ID + Client Secret).
///
/// The token is kept in secure storage and is only ever attached to requests
/// whose host equals the configured Ente server host, by both HTTP stacks:
/// [CfAccessInterceptor] for Dart/Dio and a header hook in the Rust HTTP layer
/// (fed through [syncToRust]). It is never sent to ente.io hosts.
class CfAccessStore {
  CfAccessStore._();
  static final CfAccessStore instance = CfAccessStore._();

  static final _logger = Logger('CfAccessStore');
  static const _kId = 'cf_access_client_id';
  static const _kSecret = 'cf_access_client_secret';
  final FlutterSecureStorage _storage = const FlutterSecureStorage();

  String _id = '';
  String _secret = '';
  String _endpoint = '';
  int _syncGeneration = 0;

  bool get hasToken => _id.isNotEmpty && _secret.isNotEmpty;
  String get clientId => _id;
  String get clientSecret => _secret;

  /// Never hand the token to Ente's own servers.
  static bool isEnteHost(String host) {
    final h = host.toLowerCase();
    return h == 'ente.io' ||
        h.endsWith('.ente.io') ||
        h == 'ente.com' ||
        h.endsWith('.ente.com');
  }

  Future<void> load() async {
    try {
      _id = await _storage.read(key: _kId) ?? '';
      _secret = await _storage.read(key: _kSecret) ?? '';
    } catch (_) {
      // Never let a secure-storage problem break app start-up.
      _id = '';
      _secret = '';
    }
  }

  Future<void> save(String id, String secret) async {
    await _storage.write(key: _kId, value: id);
    await _storage.write(key: _kSecret, value: secret);
    _id = id;
    _secret = secret;
    unawaited(syncToRust(_endpoint));
  }

  Future<void> clear() async {
    await _storage.delete(key: _kId);
    await _storage.delete(key: _kSecret);
    _id = '';
    _secret = '';
    unawaited(syncToRust(_endpoint));
  }

  Map<String, String> headers() => hasToken
      ? {'CF-Access-Client-Id': _id, 'CF-Access-Client-Secret': _secret}
      : <String, String>{};

  /// Headers for a request to [endpoint]; empty for Ente's own hosts.
  Map<String, String> headersFor(String endpoint) {
    final host = Uri.tryParse(endpoint)?.host ?? '';
    if (!hasToken || host.isEmpty || isEnteHost(host)) {
      return <String, String>{};
    }
    return headers();
  }

  /// For requests to an endpoint the user has just typed in (the ping in
  /// developer settings), where the interceptor does not know the host yet.
  Options dioOptionsFor(String endpoint) {
    // The endpoint is being tested right now: make sure the Rust layer knows
    // the same host, in case the endpoint-changed hook has not run yet.
    unawaited(syncToRust(endpoint));
    return Options(headers: headersFor(endpoint));
  }

  /// Tells the Rust HTTP layer which host gets the token (or clears it).
  /// Retries for a few seconds in case the Rust library is not initialised yet.
  Future<void> syncToRust(String endpoint) async {
    _endpoint = endpoint;
    final host = Uri.tryParse(endpoint)?.host ?? '';
    final send = hasToken && host.isNotEmpty && !isEnteHost(host);
    final generation = ++_syncGeneration;
    for (var attempt = 0; attempt < 20; attempt++) {
      if (generation != _syncGeneration) return; // superseded by a newer sync
      try {
        await cf_rust.setCfAccessToken(
          host: send ? host : '',
          clientId: send ? _id : '',
          clientSecret: send ? _secret : '',
        );
        _logger.info('Rust token sync: send=$send host=$host hasToken=$hasToken');
        return;
      } catch (e) {
        if (attempt == 19) {
          _logger.warning('Could not pass the token to the Rust layer: $e');
          return;
        }
        await Future<void>.delayed(const Duration(milliseconds: 500));
      }
    }
  }
}

/// Adds the service-token headers, but only when the request goes to the
/// host of [endpoint]. Requests to any other host (S3 pre-signed URLs, CDNs,
/// ...) are passed through untouched so the secret never leaves.
class CfAccessInterceptor extends Interceptor {
  CfAccessInterceptor(String endpoint)
    : _host = Uri.tryParse(endpoint)?.host ?? '';

  final String _host;

  @override
  void onRequest(RequestOptions options, RequestInterceptorHandler handler) {
    final store = CfAccessStore.instance;
    if (store.hasToken &&
        _host.isNotEmpty &&
        !CfAccessStore.isEnteHost(_host) &&
        options.uri.host == _host) {
      options.headers.addAll(store.headers());
    }
    handler.next(options);
  }
}
'''

SECTION_DART = '''import 'package:ente_components/ente_components.dart';
import 'package:flutter/material.dart';
import 'package:photos/core/network/cf_access_store.dart';
import 'package:photos/src/rust/api/cf_access_api.dart' as cf_rust;
import 'package:photos/theme/ente_theme.dart';
import 'package:photos/ui/notification/toast.dart';

/// Developer-settings section for the Cloudflare Access service token.
class CfAccessTokenSection extends StatefulWidget {
  const CfAccessTokenSection({super.key});

  @override
  State<CfAccessTokenSection> createState() => _CfAccessTokenSectionState();
}

class _CfAccessTokenSectionState extends State<CfAccessTokenSection> {
  final _idController = TextEditingController(
    text: CfAccessStore.instance.clientId,
  );
  final _secretController = TextEditingController();
  bool _hasToken = CfAccessStore.instance.hasToken;
  String _rustState = "";

  Future<void> _checkRust() async {
    String state;
    try {
      state = await cf_rust.cfAccessState();
    } catch (e) {
      state = "error: $e";
    }
    if (!mounted) return;
    setState(() => _rustState = state);
  }

  @override
  void dispose() {
    _idController.dispose();
    _secretController.dispose();
    super.dispose();
  }

  Future<void> _save() async {
    final id = _idController.text.trim();
    final secret = _secretController.text.trim();
    if (id.isEmpty || secret.isEmpty) {
      showToast(context, "Enter both Client ID and Client Secret");
      return;
    }
    await CfAccessStore.instance.save(id, secret);
    _secretController.clear();
    if (!mounted) return;
    setState(() => _hasToken = true);
    showToast(context, "Token saved");
  }

  Future<void> _clear() async {
    await CfAccessStore.instance.clear();
    _idController.clear();
    _secretController.clear();
    if (!mounted) return;
    setState(() => _hasToken = false);
    showToast(context, "Token removed");
  }

  @override
  Widget build(BuildContext context) {
    final colorScheme = getEnteColorScheme(context);
    final textTheme = getEnteTextTheme(context);
    return Column(
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Text("Cloudflare Access service token", style: textTheme.largeBold),
        const SizedBox(height: 8),
        Text(
          _hasToken
              ? "A token is saved. It is sent only to your own server endpoint's host, never to ente.io."
              : "No token saved. Save it before saving the endpoint below.",
          style: Theme.of(context).textTheme.bodyMedium?.copyWith(
            color: colorScheme.content,
          ),
        ),
        const SizedBox(height: 12),
        TextField(
          controller: _idController,
          autocorrect: false,
          enableSuggestions: false,
          decoration: const InputDecoration(labelText: "Client ID"),
        ),
        const SizedBox(height: 12),
        TextField(
          controller: _secretController,
          obscureText: true,
          autocorrect: false,
          enableSuggestions: false,
          decoration: const InputDecoration(labelText: "Client Secret"),
        ),
        const SizedBox(height: 12),
        ButtonComponent(label: "Save token", onTap: _save),
        if (_hasToken) ...[
          const SizedBox(height: 12),
          ButtonComponent(label: "Remove token", onTap: _clear),
        ],
        const SizedBox(height: 12),
        ButtonComponent(label: "Check Rust state", onTap: _checkRust),
        if (_rustState.isNotEmpty) ...[
          const SizedBox(height: 8),
          SelectableText(_rustState),
        ],
      ],
    );
  }
}
'''

OVERLAY_MEMBERS = '''
  // Added at build time by apply_cf_token_patch.py: the real PushService has
  // these (iOS only), the F-Droid stub has no push at all.
  static bool get canRefreshPushRegistration => false;

  Future<bool> refreshPushRegistration() async => false;
'''

# ==========================================================================
# Rust snippets
# ==========================================================================
RUST_HTTP_ITEMS = '''
// ---- Added at build time by apply_cf_token_patch.py ------------------------
const CF_ACCESS_CLIENT_ID: reqwest::header::HeaderName =
    reqwest::header::HeaderName::from_static("cf-access-client-id");
const CF_ACCESS_CLIENT_SECRET: reqwest::header::HeaderName =
    reqwest::header::HeaderName::from_static("cf-access-client-secret");

struct CfAccess {
    host: String,
    client_id: String,
    client_secret: String,
}

static CF_ACCESS: RwLock<Option<CfAccess>> = RwLock::new(None);
static CF_SEEN: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
static CF_ATTACHED: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
static CF_LAST_ORIGIN: RwLock<String> = RwLock::new(String::new());

/// Sets the Cloudflare Access service token. It is attached to API requests
/// whose origin host equals `host`, and to no other request. Empty arguments
/// clear it.
pub fn set_cf_access(host: String, client_id: String, client_secret: String) {
    let value = if host.is_empty() || client_id.is_empty() || client_secret.is_empty() {
        None
    } else {
        Some(CfAccess {
            host,
            client_id,
            client_secret,
        })
    };
    *CF_ACCESS.write().unwrap_or_else(PoisonError::into_inner) = value;
}

/// Debug helper: what the Rust layer currently knows and has done.
pub fn cf_access_state() -> String {
    let host = match &*CF_ACCESS.read().unwrap_or_else(PoisonError::into_inner) {
        Some(cf) => cf.host.clone(),
        None => String::from("<none>"),
    };
    let last = CF_LAST_ORIGIN
        .read()
        .unwrap_or_else(PoisonError::into_inner)
        .clone();
    format!(
        "token_host={}, requests_seen={}, attached={}, last_origin={}",
        host,
        CF_SEEN.load(std::sync::atomic::Ordering::Relaxed),
        CF_ATTACHED.load(std::sync::atomic::Ordering::Relaxed),
        last
    )
}

fn cf_apply(
    builder: reqwest::RequestBuilder,
    name: reqwest::header::HeaderName,
    value: &str,
) -> reqwest::RequestBuilder {
    match reqwest::header::HeaderValue::from_str(value) {
        Ok(mut v) => {
            v.set_sensitive(true);
            builder.header(name, v)
        }
        Err(_) => builder,
    }
}
// -----------------------------------------------------------------------------

'''

# lines are indented with the indentation captured at the anchor
RUST_REQUEST_BLOCK_LINES = [
    "{",
    "    let cf_origin = reqwest::Url::parse(&self.origin)",
    "        .ok()",
    "        .and_then(|u| u.host_str().map(|h| h.to_string()))",
    "        .unwrap_or_default();",
    "    CF_SEEN.fetch_add(1, std::sync::atomic::Ordering::Relaxed);",
    "    *CF_LAST_ORIGIN.write().unwrap_or_else(PoisonError::into_inner) = cf_origin.clone();",
    "    if let Some(cf) = &*CF_ACCESS.read().unwrap_or_else(PoisonError::into_inner) {",
    "        if cf_origin.eq_ignore_ascii_case(&cf.host) {",
    "            CF_ATTACHED.fetch_add(1, std::sync::atomic::Ordering::Relaxed);",
    "            builder = cf_apply(builder, CF_ACCESS_CLIENT_ID, &cf.client_id);",
    "            builder = cf_apply(builder, CF_ACCESS_CLIENT_SECRET, &cf.client_secret);",
    "        }",
    "    }",
    "}",
]

RUST_FRB_API = '''//! Cloudflare Access service token plumbing (added at build time by
//! apply_cf_token_patch.py).

/// Passes the Cloudflare Access service token to the Rust HTTP layer. It is
/// attached only to API requests for `host`. Empty arguments clear it.
pub fn set_cf_access_token(host: String, client_id: String, client_secret: String) {
    ente_core::http::set_cf_access(host, client_id, client_secret);
}

/// Debug helper shown in developer settings ("Check Rust state").
pub fn cf_access_state() -> String {
    ente_core::http::cf_access_state()
}
'''

IMPORT_STORE = 'import "package:photos/core/network/cf_access_store.dart";\n'
IMPORT_SECTION = 'import "package:photos/core/network/cf_access_token_section.dart";\n'


# ==========================================================================
# helpers
# ==========================================================================
def die(msg):
    print("\nERROR: " + msg, file=sys.stderr)
    sys.exit(1)


def repo_root():
    if len(sys.argv) > 1:
        return Path(sys.argv[1]).resolve()
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return Path(out)
    except Exception:
        return Path.cwd()


def read(path):
    raw = path.read_bytes().decode("utf-8")
    crlf = "\r\n" in raw
    return raw.replace("\r\n", "\n"), crlf


def write(path, text, crlf):
    if crlf:
        text = text.replace("\n", "\r\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def sub_once(text, pattern, repl, label):
    matches = list(re.finditer(pattern, text, re.M))
    if len(matches) != 1:
        die(
            f"{label}: expected exactly 1 match, found {len(matches)}.\n"
            "Upstream probably restructured this file. Nothing was written. "
            "Send me this file and I will adjust the patch."
        )
    m = matches[0]
    new = repl(m) if callable(repl) else repl
    return text[: m.start()] + new + text[m.end():]


# ==========================================================================
# Dart patches
# ==========================================================================
def patch_network(t):
    names = re.findall(r"^[ \t]*late\s+(?:final\s+)?Dio\s+(_\w+)\s*;", t, re.M)
    if len(names) < 2:
        die(
            "network.dart: could not find the `late Dio _x;` fields of NetworkClient "
            f"(found {names}). Upstream probably restructured the class."
        )

    t = sub_once(
        t,
        r"^import ['\"]package:photos/core/network/ente_interceptor\.dart['\"];\n",
        lambda m: m.group(0) + IMPORT_STORE,
        "network.dart: import",
    )
    # load the token as the first statement of init()
    t = sub_once(
        t,
        r"^([ \t]*)Future<void> init\([^)]*\)\s*async\s*\{\n",
        lambda m: m.group(0) + f"{m.group(1)}  await CfAccessStore.instance.load();\n",
        "network.dart: init()",
    )
    dio_list = ", ".join(names)

    def wrapper(m):
        ind = m.group(1)
        return (
            f"{ind}void _setupInterceptors(String endpoint) {{\n"
            f"{ind}  _setupInterceptorsUpstream(endpoint);\n"
            f"{ind}  // Added at build time by apply_cf_token_patch.py\n"
            f"{ind}  for (final dio in <Dio>[{dio_list}]) {{\n"
            f"{ind}    dio.interceptors.removeWhere((i) => i is CfAccessInterceptor);\n"
            f"{ind}    dio.interceptors.add(CfAccessInterceptor(endpoint));\n"
            f"{ind}  }}\n"
            f"{ind}  // the Rust HTTP layer (login, accounts, ...) needs the token too\n"
            f"{ind}  unawaited(CfAccessStore.instance.syncToRust(endpoint));\n"
            f"{ind}}}\n\n"
            f"{ind}void _setupInterceptorsUpstream(String endpoint) {{\n"
        )

    t = sub_once(
        t,
        r"^([ \t]*)void _setupInterceptors\(String endpoint\)\s*\{\n",
        wrapper,
        "network.dart: _setupInterceptors()",
    )
    if not re.search(r"^import ['\"]dart:async['\"];", t, re.M):
        t = "import 'dart:async';\n" + t  # for unawaited()
    return t, names


def patch_page(t):
    t = sub_once(
        t,
        r"^import ['\"]package:photos/core/event_bus\.dart['\"];\n",
        lambda m: m.group(0) + IMPORT_STORE + IMPORT_SECTION,
        "developer settings page: imports",
    )
    t = sub_once(
        t,
        r"child: Padding\(\s*padding: const EdgeInsets\.symmetric\(horizontal: 16\),",
        lambda m: "child: SingleChildScrollView(\n"
        "          padding: const EdgeInsets.symmetric(horizontal: 16),",
        "developer settings page: scroll view",
    )
    t = sub_once(
        t,
        r"^[ \t]*TextInputComponent\(\s*label: context\.strings\.serverEndpoint,",
        lambda m: "              const CfAccessTokenSection(),\n"
        "              const SizedBox(height: 32),\n" + m.group(0),
        "developer settings page: token section",
    )
    t = sub_once(
        t,
        r"(\.get\(\s*['\"]\$endpoint/ping['\"],)(\s*)\)",
        lambda m: m.group(1)
        + "\n        options: CfAccessStore.instance.dioOptionsFor(endpoint),"
        + m.group(2)
        + ")",
        "developer settings page: ping with token",
    )
    return t


def patch_overlay_push_service(t):
    if "canRefreshPushRegistration" in t and "refreshPushRegistration" in t:
        return None
    return sub_once(
        t,
        r"^[ \t]*static bool shouldSync\(Object message\) => false;\n",
        lambda m: m.group(0) + OVERLAY_MEMBERS,
        "fdroid overlay push_service.dart",
    )


def ensure_secure_storage(photos, root):
    pub = photos / "pubspec.yaml"
    text, crlf = read(pub)
    if re.search(r"^[ \t]+flutter_secure_storage:", text, re.M):
        return None
    ver = None
    lock = root / "mobile" / "pubspec.lock"
    if lock.exists():
        lt, _ = read(lock)
        m = re.search(
            r'^  flutter_secure_storage:\n(?:[ ]{4,}.*\n)*?[ ]{4}version: "([^"]+)"',
            lt,
            re.M,
        )
        if m:
            ver = m.group(1)
    if not ver:
        die(
            "flutter_secure_storage is not a dependency of the photos app and I could "
            "not find its version in mobile/pubspec.lock.\n"
            "Locally run `cd mobile/apps/photos && flutter pub add flutter_secure_storage`, "
            "or tell me what the build log says."
        )
    new = re.sub(
        r"^dependencies:\n",
        lambda m: m.group(0) + f"  flutter_secure_storage: {ver}\n",
        text,
        count=1,
        flags=re.M,
    )
    if new == text:
        die("Could not find a top-level 'dependencies:' in pubspec.yaml.")
    return pub, new, crlf, ver


# ==========================================================================
# Rust patches
# ==========================================================================
def patch_http_rs(t):
    # module-level items go right before `impl Api {`
    t = sub_once(
        t,
        r"^impl Api \{\n",
        lambda m: RUST_HTTP_ITEMS.lstrip("\n") + m.group(0),
        "http.rs: items before impl Api",
    )

    def request_block(m):
        ind = m.group(1)
        block = "".join(f"{ind}{line}\n" for line in RUST_REQUEST_BLOCK_LINES)
        return m.group(0) + block

    t = sub_once(
        t,
        r"^([ \t]*)if let Some\(auth\) = &\*self\.auth\.read\(\)\.unwrap_or_else\(PoisonError::into_inner\) \{\n"
        r"[ \t]*builder = auth\.apply\(builder\);\n[ \t]*\}\n",
        request_block,
        "http.rs: Api::request",
    )
    # sanity: the fields / imports the inserted code relies on
    for needle in ("origin: String,", "PoisonError", "RwLock"):
        if needle not in t:
            die(f"http.rs: `{needle}` no longer exists, the patch needs updating.")
    return t


def patch_frb_mod(t):
    return sub_once(
        t,
        r"^pub mod cast_api;\n",
        lambda m: m.group(0) + "pub mod cf_access_api;\n",
        "frb api/mod.rs",
    )


# ==========================================================================
# main
# ==========================================================================
def main():
    root = repo_root()
    photos = root / "mobile" / "apps" / "photos"
    if not photos.is_dir():
        die(f"{photos} not found. Pass the repo root as the first argument.")

    lib = photos / "lib"
    net_path = lib / "core" / "network" / "network.dart"
    store_path = lib / "core" / "network" / "cf_access_store.dart"
    section_path = lib / "core" / "network" / "cf_access_token_section.dart"
    mtls_path = lib / "core" / "network" / "mtls_cert_store.dart"
    overlay_path = photos / "fdroid" / "overlay" / "lib" / "services" / "push_service.dart"
    http_path = root / "rust" / "crates" / "core" / "src" / "http.rs"
    frb_dir = root / "rust" / "bindings" / "frb" / "photos" / "src" / "api"
    frb_mod_path = frb_dir / "mod.rs"
    frb_api_path = frb_dir / "cf_access_api.rs"

    for p in (net_path, http_path, frb_mod_path):
        if not p.is_file():
            die(f"{p} not found. Is this the Ente monorepo root?")

    pages = [
        p
        for p in lib.rglob("developer_settings_page.dart")
        if "class DeveloperSettingsPage" in p.read_text(encoding="utf-8", errors="ignore")
    ]
    if len(pages) != 1:
        die(f"Expected exactly one developer_settings_page.dart, found {len(pages)}: {pages}")
    page_path = pages[0]

    net, net_crlf = read(net_path)
    page, page_crlf = read(page_path)
    http, http_crlf = read(http_path)
    frb_mod, frb_mod_crlf = read(frb_mod_path)
    rel = lambda p: p.relative_to(root)

    if mtls_path.exists() or "MtlsCertStore" in net or "MtlsCertStore" in page:
        die(
            "The earlier mTLS patch is present in the working tree. Undo it first:\n"
            f"    git rm -f --ignore-unmatch {rel(mtls_path)}\n"
            f"    git checkout -- {rel(net_path)} {rel(page_path)}"
        )

    markers = [
        "CfAccess" in net,
        "CfAccess" in page,
        "set_cf_access" in http,
        "cf_access_api" in frb_mod,
        store_path.exists(),
        section_path.exists(),
        frb_api_path.exists(),
    ]
    if all(markers):
        print("Service-token patch is already applied. Nothing to do.")
        return
    if any(markers):
        die(
            "The patch looks partially applied (e.g. an older version of this script ran). "
            "Restore a clean tree and re-run:\n"
            f"    git checkout -- {rel(net_path)} {rel(page_path)} {rel(http_path)} {rel(frb_mod_path)}\n"
            f"    git rm -f --ignore-unmatch {rel(store_path)} {rel(section_path)} {rel(frb_api_path)}"
        )

    # compute everything first, write afterwards
    new_net, dio_names = patch_network(net)
    new_page = patch_page(page)
    new_http = patch_http_rs(http)
    new_frb_mod = patch_frb_mod(frb_mod)
    new_overlay = None
    overlay_crlf = False
    if overlay_path.is_file():
        ov, overlay_crlf = read(overlay_path)
        new_overlay = patch_overlay_push_service(ov)
    pub_change = ensure_secure_storage(photos, root)

    write(store_path, STORE_DART, False)
    write(section_path, SECTION_DART, False)
    write(frb_api_path, RUST_FRB_API, False)
    write(net_path, new_net, net_crlf)
    write(page_path, new_page, page_crlf)
    write(http_path, new_http, http_crlf)
    write(frb_mod_path, new_frb_mod, frb_mod_crlf)
    if new_overlay is not None:
        write(overlay_path, new_overlay, overlay_crlf)
    if pub_change:
        write(pub_change[0], pub_change[1], pub_change[2])

    print("Patched:")
    for p, note in [
        (store_path, "new"),
        (section_path, "new"),
        (frb_api_path, "new"),
    ]:
        print(f"  + {rel(p)}  ({note})")
    print(f"  ~ {rel(net_path)}  (Dart interceptor on: {', '.join(dio_names)})")
    print(f"  ~ {rel(page_path)}")
    print(f"  ~ {rel(http_path)}  (Rust: header added in Api::request)")
    print(f"  ~ {rel(frb_mod_path)}")
    if new_overlay is not None:
        print(f"  ~ {rel(overlay_path)}  (added the push-registration stubs)")
    if pub_change:
        print(f"  ~ {rel(pub_change[0])}  (added flutter_secure_storage: {pub_change[3]})")

    # ---- heads-up scans --------------------------------------------------
    notes = []

    # does the generated-binding import path follow the usual api/<file>.dart layout?
    seen_api_import = any(
        re.search(r"package:photos/src/rust/api/\w+\.dart", p.read_text(encoding="utf-8", errors="ignore"))
        for p in lib.rglob("*.dart")
        if p not in (store_path,)
    )
    if not seen_api_import:
        notes.append(
            "No existing import of package:photos/src/rust/api/<file>.dart was found, so the "
            "binding path in cf_access_store.dart follows the standard flutter_rust_bridge "
            "layout by convention. If the Dart build says that file does not exist, tell me."
        )

    others = []
    for p in lib.rglob("*.dart"):
        if p in (net_path, store_path, section_path):
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"\bDio\(", txt) or "package:http/" in txt:
            others.append(str(rel(p)))
    if others:
        notes.append(
            f"{len(others)} Dart files create their own HTTP clients and will NOT send the token "
            "(harmless unless one talks to your Ente server): " + ", ".join(sorted(others)[:10])
            + (" ..." if len(others) > 10 else "")
        )

    rust_clients = []
    for p in (root / "rust" / "crates").rglob("*.rs"):
        s = str(p)
        if p == http_path or "/tests/" in s or "/examples/" in s or "/benches/" in s:
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"reqwest::Client::(builder|new)\(|\bClient::builder\(\)", txt):
            rust_clients.append(str(rel(p)))
    if rust_clients:
        notes.append(
            "Rust files that build their own reqwest client (bypassing ente_core::http, so no token): "
            + ", ".join(sorted(rust_clients)[:10])
        )

    if notes:
        print("\nNOTE:")
        for n in notes:
            print("  - " + n)
            if os.environ.get("GITHUB_ACTIONS"):
                print("::notice::" + n)


if __name__ == "__main__":
    main()
