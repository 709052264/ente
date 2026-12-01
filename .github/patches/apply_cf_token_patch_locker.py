#!/usr/bin/env python3
"""Patch an Ente monorepo checkout so the Ente LOCKER Android app sends a
Cloudflare Access service token (CF-Access-Client-Id / CF-Access-Client-Secret)
to the configured Ente server, and ONLY to that server's host, ONLY over https.

Run it at BUILD TIME in CI on a fresh checkout (the fork stays identical to upstream):

    python3 .github/patches/apply_cf_token_patch_locker.py "$GITHUB_WORKSPACE"

This script re-uses the Rust patch and the helpers of apply_cf_token_patch.py, so
BOTH files must sit next to each other in .github/patches/.

Locker talks to the server through three paths, all covered:
  * Dart / Dio  - the shared mobile/packages/network (Network._dio / _enteDio)
  * Rust        - ente_core::http::Api (login, accounts, contacts, ...)
  * the developer-settings page (shared mobile/packages/accounts) - token fields,
    and the endpoint ping sends the token

What it changes
  Dart
    + mobile/packages/configuration/lib/cf_access_store.dart     token storage + rules
    + mobile/packages/network/lib/cf_access_interceptor.dart     Dio interceptor
    + mobile/packages/accounts/lib/pages/cf_access_token_section.dart   token fields
    + mobile/apps/locker/lib/services/cf_access_rust.dart        hands the token to Rust
    ~ mobile/packages/network/lib/network.dart                   interceptor, load, endpoint
    ~ mobile/packages/accounts/lib/pages/developer_settings_page.dart   section + ping
    ~ mobile/apps/locker/lib/main.dart                           registers the Rust hand-over
  Rust
    ~ rust/crates/core/src/http.rs                               token + header in Api::request
    + rust/bindings/frb/locker/src/api/cf_access_api.rs          FRB function Dart calls
    ~ rust/bindings/frb/locker/src/api/mod.rs                    registers that module

Safety: the token is never sent to ente.io / ente.com hosts, never to a host other
than the configured server, and only over https (an http:// endpoint keeps working,
it just gets no token).

Nothing is written unless every edit can be applied. If upstream restructured a spot
so an anchor no longer matches, the script fails within seconds (before the long
build) and says which file to look at.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import apply_cf_token_patch as base  # noqa: E402  (Rust patch + helpers)

die = base.die
read = base.read
write = base.write
sub_once = base.sub_once

# ==========================================================================
# New Dart files
# ==========================================================================
STORE_DART = '''import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';

/// Passes the token to the Rust HTTP layer. Registered by the app once its
/// Rust library is initialised.
typedef CfAccessRustSetter =
    Future<void> Function(String host, String clientId, String clientSecret);

/// Holds the Cloudflare Access service token (Client ID + Client Secret).
///
/// The token is kept in secure storage and is only ever attached to https
/// requests whose host equals the configured Ente server host, by both HTTP
/// stacks: the Dio interceptor and a header hook in the Rust HTTP layer.
/// It is never sent to ente.io / ente.com hosts.
class CfAccessStore {
  CfAccessStore._();
  static final CfAccessStore instance = CfAccessStore._();

  static const _kId = 'cf_access_client_id';
  static const _kSecret = 'cf_access_client_secret';
  final FlutterSecureStorage _storage = const FlutterSecureStorage();

  String _id = '';
  String _secret = '';
  String _endpoint = '';
  CfAccessRustSetter? _rustSetter;
  int _syncGeneration = 0;

  bool get hasToken => _id.isNotEmpty && _secret.isNotEmpty;
  String get clientId => _id;

  /// Never hand the token to Ente's own servers.
  static bool isEnteHost(String host) {
    final h = host.toLowerCase();
    return h == 'ente.io' ||
        h.endsWith('.ente.io') ||
        h == 'ente.com' ||
        h.endsWith('.ente.com');
  }

  /// The token goes only to https endpoints (never in clear text), and never
  /// to Ente's own hosts.
  static bool isEligible(Uri uri) =>
      uri.scheme == 'https' && uri.host.isNotEmpty && !isEnteHost(uri.host);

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
    unawaited(syncToRust());
  }

  Future<void> clear() async {
    await _storage.delete(key: _kId);
    await _storage.delete(key: _kSecret);
    _id = '';
    _secret = '';
    unawaited(syncToRust());
  }

  Map<String, String> headers() => hasToken
      ? {'CF-Access-Client-Id': _id, 'CF-Access-Client-Secret': _secret}
      : <String, String>{};

  /// Headers for a request to [endpoint]; empty unless it is an https
  /// endpoint that is not one of Ente's own hosts.
  Map<String, String> headersFor(String endpoint) {
    final uri = Uri.tryParse(endpoint);
    if (!hasToken || uri == null || !isEligible(uri)) {
      return <String, String>{};
    }
    return headers();
  }

  /// Called by the network layer whenever the endpoint is (re)configured.
  void attachEndpoint(String endpoint) {
    _endpoint = endpoint;
    unawaited(syncToRust());
  }

  /// Called by the app once its Rust library is ready.
  void setRustSetter(CfAccessRustSetter setter) {
    _rustSetter = setter;
    unawaited(syncToRust());
  }

  /// Tells the Rust HTTP layer which host gets the token (or clears it).
  Future<void> syncToRust() async {
    final setter = _rustSetter;
    if (setter == null) return;
    final uri = Uri.tryParse(_endpoint);
    var host = '';
    if (hasToken && uri != null && isEligible(uri)) {
      host = uri.host;
    }
    final send = host.isNotEmpty;
    final generation = ++_syncGeneration;
    try {
      await setter(host, send ? _id : '', send ? _secret : '');
    } catch (e) {
      if (generation == _syncGeneration) {
        debugPrint('CfAccessStore: could not pass the token to Rust: $e');
      }
    }
  }
}
'''

INTERCEPTOR_DART = '''import 'package:dio/dio.dart';
import 'package:ente_configuration/cf_access_store.dart';

/// Adds the service-token headers, but only when the request goes over https
/// to the host of [endpoint]. Requests to any other host (S3 pre-signed URLs,
/// CDNs, ...) are passed through untouched so the secret never leaves.
class CfAccessInterceptor extends Interceptor {
  CfAccessInterceptor(String endpoint) : _endpoint = Uri.tryParse(endpoint);

  final Uri? _endpoint;

  @override
  void onRequest(RequestOptions options, RequestInterceptorHandler handler) {
    final endpoint = _endpoint;
    final store = CfAccessStore.instance;
    if (store.hasToken &&
        endpoint != null &&
        CfAccessStore.isEligible(endpoint) &&
        options.uri.scheme == 'https' &&
        options.uri.host == endpoint.host) {
      options.headers.addAll(store.headers());
    }
    handler.next(options);
  }
}
'''

SECTION_DART = '''import 'package:ente_components/ente_components.dart';
import 'package:ente_configuration/cf_access_store.dart';
import 'package:flutter/material.dart';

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
      await showErrorBottomSheetComponent<void>(
        context: context,
        title: "Missing value",
        message: "Enter both Client ID and Client Secret",
      );
      return;
    }
    await CfAccessStore.instance.save(id, secret);
    _secretController.clear();
    if (!mounted) return;
    setState(() => _hasToken = true);
    showToastComponent(
      context,
      "Token saved",
      state: BannerComponentState.success,
    );
  }

  Future<void> _clear() async {
    await CfAccessStore.instance.clear();
    _idController.clear();
    _secretController.clear();
    if (!mounted) return;
    setState(() => _hasToken = false);
    showToastComponent(
      context,
      "Token removed",
      state: BannerComponentState.success,
    );
  }

  @override
  Widget build(BuildContext context) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        ExcludeSemantics(
          child: Text(
            "Cloudflare Access service token",
            style: TextStyles.bodyBold.copyWith(
              color: context.componentColors.textBase,
            ),
          ),
        ),
        const SizedBox(height: Spacing.sm),
        Text(
          _hasToken
              ? "A token is saved. It is sent only over https to your own server endpoint's host, never to ente.io."
              : "No token saved. Save it before saving the endpoint below.",
          style: Theme.of(context).textTheme.bodyMedium,
        ),
        const SizedBox(height: Spacing.lg),
        TextField(
          controller: _idController,
          autocorrect: false,
          enableSuggestions: false,
          decoration: const InputDecoration(labelText: "Client ID"),
        ),
        const SizedBox(height: Spacing.lg),
        TextField(
          controller: _secretController,
          obscureText: true,
          autocorrect: false,
          enableSuggestions: false,
          decoration: const InputDecoration(labelText: "Client Secret"),
        ),
        const SizedBox(height: Spacing.lg),
        ButtonComponent(
          label: "Save token",
          onTap: _save,
          shouldShowSuccessState: false,
        ),
        if (_hasToken) ...[
          const SizedBox(height: Spacing.sm),
          ButtonComponent(
            label: "Remove token",
            onTap: _clear,
            shouldShowSuccessState: false,
          ),
        ],
      ],
    );
  }
}
'''

RUST_REGISTER_DART = '''import 'package:ente_configuration/cf_access_store.dart';
import 'package:locker/src/rust/api/cf_access_api.dart' as cf_rust;

/// Added at build time by apply_cf_token_patch_locker.py: lets the shared
/// token store hand the token to this app's Rust library.
void registerCfAccessRust() {
  CfAccessStore.instance.setRustSetter(
    (host, clientId, clientSecret) => cf_rust.setCfAccessToken(
      host: host,
      clientId: clientId,
      clientSecret: clientSecret,
    ),
  );
}
'''


# ==========================================================================
# Dart patches
# ==========================================================================
def patch_network(t):
    names = re.findall(r"^[ \t]*late\s+(?:final\s+)?Dio\s+(_\w+)\s*;", t, re.M)
    if len(names) < 2:
        die(
            "packages/network/lib/network.dart: could not find the `late Dio _x;` fields "
            f"(found {names}). Upstream probably restructured the class."
        )
    t = sub_once(
        t,
        r"^import ['\"]package:ente_configuration/base_configuration\.dart['\"];\n",
        lambda m: m.group(0)
        + "import 'package:ente_configuration/cf_access_store.dart';\n"
        + "import 'package:ente_network/cf_access_interceptor.dart';\n",
        "network.dart: imports",
    )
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
            f"{ind}void _setupInterceptors(BaseConfiguration configuration) {{\n"
            f"{ind}  _setupInterceptorsUpstream(configuration);\n"
            f"{ind}  // Added at build time by apply_cf_token_patch_locker.py\n"
            f"{ind}  final cfEndpoint = configuration.getHttpEndpoint();\n"
            f"{ind}  for (final dio in <Dio>[{dio_list}]) {{\n"
            f"{ind}    dio.interceptors.removeWhere((i) => i is CfAccessInterceptor);\n"
            f"{ind}    dio.interceptors.add(CfAccessInterceptor(cfEndpoint));\n"
            f"{ind}  }}\n"
            f"{ind}  // the Rust HTTP layer (login, accounts, ...) needs the token too\n"
            f"{ind}  CfAccessStore.instance.attachEndpoint(cfEndpoint);\n"
            f"{ind}}}\n\n"
            f"{ind}void _setupInterceptorsUpstream(BaseConfiguration configuration) {{\n"
        )

    t = sub_once(
        t,
        r"^([ \t]*)void _setupInterceptors\(BaseConfiguration configuration\)\s*\{\n",
        wrapper,
        "network.dart: _setupInterceptors()",
    )
    return t, names


def patch_page(t):
    t = sub_once(
        t,
        r"^import ['\"]package:dio/dio\.dart['\"];\n",
        lambda m: m.group(0)
        + "import 'package:ente_accounts/pages/cf_access_token_section.dart';\n"
        + "import 'package:ente_configuration/cf_access_store.dart';\n",
        "developer settings page: imports",
    )
    t = sub_once(
        t,
        r"(sliver: SliverToBoxAdapter\(\s*child: Column\(\s*children: \[\n)([ \t]*)"
        r"(Column\(\s*crossAxisAlignment: CrossAxisAlignment\.start,)",
        lambda m: m.group(1)
        + m.group(2) + "const CfAccessTokenSection(),\n"
        + m.group(2) + "const SizedBox(height: Spacing.xxl),\n"
        + m.group(2) + m.group(3),
        "developer settings page: token section",
    )
    t = sub_once(
        t,
        r"await Dio\(\)\.get\('\$endpoint/ping'\)",
        lambda m: "await Dio().get(\n"
        "        '$endpoint/ping',\n"
        "        options: Options(headers: CfAccessStore.instance.headersFor(endpoint)),\n"
        "      )",
        "developer settings page: ping with token",
    )
    return t


def patch_main(t):
    t = sub_once(
        t,
        r"^import ['\"]package:locker/src/rust/frb_generated\.dart['\"];\n",
        lambda m: m.group(0) + "import 'package:locker/services/cf_access_rust.dart';\n",
        "locker main.dart: import",
    )
    t = sub_once(
        t,
        r"^([ \t]*)_isRustInitialized = true;\n",
        lambda m: m.group(0) + f"{m.group(1)}registerCfAccessRust();\n",
        "locker main.dart: Rust initialised hook",
    )
    return t


def patch_frb_mod(t):
    return sub_once(
        t,
        r"^pub mod init;\n",
        lambda m: m.group(0) + "pub mod cf_access_api;\n",
        "locker frb api/mod.rs",
    )


# ==========================================================================
# main
# ==========================================================================
def main():
    root = base.repo_root()
    mobile = root / "mobile"
    locker = mobile / "apps" / "locker"
    if not locker.is_dir():
        die(f"{locker} not found. Pass the repo root as the first argument.")

    net_path = mobile / "packages" / "network" / "lib" / "network.dart"
    interceptor_path = mobile / "packages" / "network" / "lib" / "cf_access_interceptor.dart"
    store_path = mobile / "packages" / "configuration" / "lib" / "cf_access_store.dart"
    page_path = mobile / "packages" / "accounts" / "lib" / "pages" / "developer_settings_page.dart"
    section_path = mobile / "packages" / "accounts" / "lib" / "pages" / "cf_access_token_section.dart"
    main_path = locker / "lib" / "main.dart"
    register_path = locker / "lib" / "services" / "cf_access_rust.dart"
    http_path = root / "rust" / "crates" / "core" / "src" / "http.rs"
    frb_dir = root / "rust" / "bindings" / "frb" / "locker" / "src" / "api"
    frb_mod_path = frb_dir / "mod.rs"
    frb_api_path = frb_dir / "cf_access_api.rs"

    for p in (net_path, page_path, main_path, http_path, frb_mod_path):
        if not p.is_file():
            die(f"{p} not found. Is this the Ente monorepo root?")

    # dependencies the new files rely on
    cfg_pub = mobile / "packages" / "configuration" / "pubspec.yaml"
    acc_pub = mobile / "packages" / "accounts" / "pubspec.yaml"
    net_pub = mobile / "packages" / "network" / "pubspec.yaml"
    for pub, dep, why in (
        (cfg_pub, "flutter_secure_storage", "the token store lives in this package"),
        (acc_pub, "ente_configuration", "the token section imports the store"),
        (net_pub, "ente_configuration", "the interceptor imports the store"),
    ):
        if not pub.is_file() or dep not in pub.read_text(encoding="utf-8"):
            die(f"{pub} does not depend on `{dep}` ({why}). The patch needs updating.")

    net, net_crlf = read(net_path)
    page, page_crlf = read(page_path)
    main_dart, main_crlf = read(main_path)
    http, http_crlf = read(http_path)
    frb_mod, frb_mod_crlf = read(frb_mod_path)
    rel = lambda p: p.relative_to(root)

    markers = [
        "CfAccess" in net,
        "CfAccess" in page,
        "registerCfAccessRust" in main_dart,
        "set_cf_access" in http,
        "cf_access_api" in frb_mod,
        store_path.exists(),
        interceptor_path.exists(),
        section_path.exists(),
        register_path.exists(),
        frb_api_path.exists(),
    ]
    if all(markers):
        print("Locker service-token patch is already applied. Nothing to do.")
        return
    if any(markers):
        die(
            "The patch looks partially applied. Restore a clean tree and re-run:\n"
            f"    git checkout -- {rel(net_path)} {rel(page_path)} {rel(main_path)} "
            f"{rel(http_path)} {rel(frb_mod_path)}\n"
            f"    git rm -f --ignore-unmatch {rel(store_path)} {rel(interceptor_path)} "
            f"{rel(section_path)} {rel(register_path)} {rel(frb_api_path)}"
        )

    # compute everything first, write afterwards
    new_net, dio_names = patch_network(net)
    new_page = patch_page(page)
    new_main = patch_main(main_dart)
    new_http = base.patch_http_rs(http)
    new_frb_mod = patch_frb_mod(frb_mod)

    write(store_path, STORE_DART, False)
    write(interceptor_path, INTERCEPTOR_DART, False)
    write(section_path, SECTION_DART, False)
    write(register_path, RUST_REGISTER_DART, False)
    write(frb_api_path, base.RUST_FRB_API, False)
    write(net_path, new_net, net_crlf)
    write(page_path, new_page, page_crlf)
    write(main_path, new_main, main_crlf)
    write(http_path, new_http, http_crlf)
    write(frb_mod_path, new_frb_mod, frb_mod_crlf)

    print("Patched (Locker):")
    for p in (store_path, interceptor_path, section_path, register_path, frb_api_path):
        print(f"  + {rel(p)}  (new)")
    print(f"  ~ {rel(net_path)}  (Dart interceptor on: {', '.join(dio_names)})")
    print(f"  ~ {rel(page_path)}")
    print(f"  ~ {rel(main_path)}")
    print(f"  ~ {rel(http_path)}  (Rust: header added in Api::request)")
    print(f"  ~ {rel(frb_mod_path)}")

    # ---- heads-up scans --------------------------------------------------
    notes = []
    skip = {net_path, store_path, interceptor_path, section_path, page_path, register_path}
    others = []
    for base_dir in (locker / "lib", mobile / "packages"):
        for p in base_dir.rglob("*.dart"):
            if p in skip or "/test/" in str(p):
                continue
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if re.search(r"\bDio\(", txt) or "package:http/" in txt:
                others.append(str(rel(p)))
    if others:
        notes.append(
            f"{len(others)} Dart files create their own HTTP clients and will NOT send the token "
            "(harmless unless one talks to your Ente server): "
            + ", ".join(sorted(others)[:10])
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
        import os

        for n in notes:
            print("  - " + n)
            if os.environ.get("GITHUB_ACTIONS"):
                print("::notice::" + n)


if __name__ == "__main__":
    main()
