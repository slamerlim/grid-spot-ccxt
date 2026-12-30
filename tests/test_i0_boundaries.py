"""Supplementary I0 boundaries; these do not certify future trading invariants."""

from __future__ import annotations

import ast
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_imported_specifications_match_recorded_source_hashes() -> None:
    manifest = json.loads((ROOT / "docs/SPECIFICATION_SOURCES.json").read_text())
    assert manifest["schema_version"] == 1
    documents = manifest["documents"]
    assert len(documents) == 4
    assert len({entry["path"] for entry in documents}) == 4
    for entry in documents:
        relative_path = Path(entry["path"])
        assert not relative_path.is_absolute()
        assert len(relative_path.parts) == 1
        source = ROOT / "docs" / relative_path
        assert hashlib.sha256(source.read_bytes()).hexdigest() == entry["sha256"]


def test_application_limits_network_imports_and_has_no_exchange_writes() -> None:
    """Guard this increment's scope; static inspection is not full effect analysis."""
    forbidden_modules = {
        "aiohttp",
        "aiohttp_socks",
        "ccxt",
        "httpx",
        "requests",
        "socket",
        "subprocess",
        "urllib.request",
        "websockets",
    }
    forbidden_calls = {
        "__import__",
        "cancel_all_orders",
        "cancel_order",
        "cancel_orders",
        "connect",
        "create_limit_buy_order",
        "create_limit_sell_order",
        "create_market_buy_order",
        "create_market_sell_order",
        "create_order",
        "create_orders",
        "eval",
        "exec",
        "popen",
        "system",
    }
    # The two builders must agree exactly. Only KuCoin's HF route selector
    # is permitted and no caller-supplied cancellation parameters can enter.
    cancel_call = (
        "client.cancel_order(external_id, symbol, {'hf': True} if self.venue == 'kucoin' else {})"
    )
    cancel_sources = []
    files = sorted((ROOT / "src/grid").rglob("*.py"))
    assert files
    for source in files:
        tree = ast.parse(source.read_text(), filename=str(source))
        for node in ast.walk(tree):
            imports: list[str] = []
            if isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imports = [node.module or ""]
            for name in imports:
                if (
                    source == ROOT / "src/grid/native/connection.py"
                    and name == "ccxt.async_support"
                ):
                    continue  # Public factory; order dispatch accepts only an invented account.
                if source == ROOT / "src/grid/research/git_identity.py" and name == "subprocess":
                    continue  # Bounded local plumbing; isolated environment and denied transports.
                if name == "subprocess" and source in {
                    ROOT / "src/grid/research/module1_reference.py",
                    ROOT / "src/grid/research/module1_lifecycle.py",
                    ROOT / "src/grid/research/module1_bars.py",
                }:
                    continue  # Authorized offline C++ parity: explicit argv, no exchange transport.
                if source == ROOT / "src/grid/operations/local.py" and name == "socket":
                    continue  # Same-user AF_UNIX only; runtime IPC tests reject IP sockets.
                if source == ROOT / "src/grid/exchange/public_routes.py" and name in {
                    "aiohttp",
                    "aiohttp_socks",
                }:
                    continue  # Public REST connector factory, never a private client.
                if source == ROOT / "src/grid/exchange/account_auth.py" and name == "aiohttp":
                    # Pin its only HTTP operation and both sessions below.
                    continue
                if (
                    source == ROOT / "src/grid/exchange/spot.py"
                    and name == "ccxt.base.precise"
                    and isinstance(node, ast.ImportFrom)
                    and [alias.name for alias in node.names] == ["Precise"]
                ):
                    continue  # Pure SDK arithmetic to verify a derived average.
                if (
                    source == ROOT / "src/grid/exchange/spot.py"
                    and name == "ccxt.async_support.base.throttler"
                    and isinstance(node, ast.ImportFrom)
                    and [alias.name for alias in node.names] == ["Throttler"]
                ):
                    continue  # The Bitfinex idle-credit adapter reuses the SDK's local queue.
                if source in {
                    ROOT / "src/grid/exchange/ccxt_transport.py",
                    ROOT / "src/grid/exchange/market_stream.py",
                    ROOT / "src/grid/exchange/spot.py",  # Independently gated private REST.
                } and name in {
                    "aiohttp",
                    "ccxt.pro",
                }:
                    continue
                if source == ROOT / "src/grid/exchange/order_audit.py" and name in {
                    "ccxt",
                    "ccxt.pro",
                }:
                    continue  # Fixed fixtures; request intercept and lower transport guards.
                assert not any(
                    name == forbidden or name.startswith(f"{forbidden}.")
                    for forbidden in forbidden_modules
                ), (source.name, name)
            if isinstance(node, ast.Call):
                called = node.func
                name = (
                    called.id
                    if isinstance(called, ast.Name)
                    else called.attr
                    if isinstance(called, ast.Attribute)
                    else ""
                )
                approved_sqlite = (
                    source == ROOT / "src/grid/persistence/storage.py"
                    and isinstance(called, ast.Attribute)
                    and isinstance(called.value, ast.Name)
                    and called.value.id == "sqlite3"
                    and called.attr == "connect"
                )
                offline_audit = (
                    source == ROOT / "src/grid/exchange/order_audit.py"
                    and name == "create_order"
                    and isinstance(called, ast.Attribute)
                    and isinstance(called.value, ast.Name)
                    and called.value.id == "client"
                    and len(node.args) == 6
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == "limit"
                    and not node.keywords
                )
                if name == "cancel_order":
                    cancel_sources.append(source.name)
                # Only the offline, pre-signing SDK guard may build a cancellation.
                guarded_cancel = (
                    source == ROOT / "src/grid/exchange/order_audit.py"
                    and name == "cancel_order"
                    and ast.unparse(node) == cancel_call
                    and any(
                        isinstance(cls, ast.ClassDef)
                        and cls.name == "PaperBuilder"
                        and any(
                            isinstance(fn, ast.AsyncFunctionDef)
                            and fn.name == "private"
                            and node in ast.walk(fn)
                            for fn in cls.body
                        )
                        for cls in tree.body
                    )
                )
                # The gated spot adapter may call only these exact SDK methods.
                spot_replay = (
                    source == ROOT / "src/grid/exchange/spot.py"
                    and name in {"create_order", "cancel_order"}
                    and ast.unparse(node)
                    in {
                        cancel_call,
                        "client.create_order(symbol, 'limit', command['side'], command['amount'], "
                        "command['price'], limit_params(client, command))",
                    }
                )
                assert (
                    spot_replay
                    or approved_sqlite
                    or offline_audit
                    or guarded_cancel
                    or name not in forbidden_calls
                ), (
                    source.name,
                    node.lineno,
                    name,
                )
    assert sorted(cancel_sources) == ["order_audit.py", "spot.py"]


def test_private_stream_http_is_limited_to_token_bootstrap() -> None:
    source = ROOT / "src/grid/exchange/account_auth.py"
    tree = ast.parse(source.read_text(), filename=str(source))
    bootstrap = next(
        fn for fn in tree.body if isinstance(fn, ast.AsyncFunctionDef) and fn.name == "_bootstrap"
    )
    sessions = []
    requests = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr == "ClientSession":
            sessions.append(ast.unparse(node))
        if node.func.attr in {
            "request",
            "post",
            "put",
            "patch",
            "delete",
            "ws_connect",
            "sign",
        } or (isinstance(node.func.value, ast.Name) and node.func.value.id in {"http", "session"}):
            assert node in ast.walk(bootstrap)
            requests.append(ast.unparse(node))
    assert sorted(requests) == [
        "client.sign(path, api, 'POST', {})",
        "http.post(URL(request['url'], encoded=True), headers=request['headers'], "
        "allow_redirects=False, ssl=True)",
    ]
    assert sorted(sessions) == [
        "aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), "
        "connector=aiohttp.TCPConnector(force_close=True))",
        "aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), "
        "trace_configs=[trace])",
    ]


def test_gitignore_excludes_private_state_and_keeps_reviewable_inputs() -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("Git is unavailable; ignore behavior cannot be checked.")
    repository = subprocess.run(
        [git, "-C", str(ROOT), "rev-parse", "--show-toplevel"],
        text=True,
        capture_output=True,
        check=False,
    )
    if repository.returncode != 0 or Path(repository.stdout.strip()) != ROOT:
        pytest.skip("Source archive is not a repository; ignore behavior cannot be checked.")
    private_paths = {
        ".env",
        ".env.production",
        "secrets/account.txt",
        "credentials/account.json",
        "account_api_key.txt",
        "private.pem",
        "private.key",
        "config.yaml",
        "config.local.yaml",
        "ledger.db",
        "ledger.db-wal",
        "ledger.db-shm",
        "operator.sock",
        "ledger.sqlite3",
        "ledger.sqlite3-wal",
        "ledger.sqlite3-shm",
        "data/candles.bin",
        "datasets/candles.bin",
        "reports/results.json",
        "benchmarks/results.json",
        "candles.parquet",
        "candles.arrow",
        "candles.ipc",
    }
    public_paths = {
        "config.example.yaml",
        "docs/PRD_GRID_SPOT_CCXT_FINAL_v2.md",
        "docs/SPECIFICATION_SOURCES.json",
        "pyproject.toml",
        "uv.lock",
        "tests/test_i0_boundaries.py",
    }
    result = subprocess.run(
        [git, "-C", str(ROOT), "check-ignore", "--no-index", "--stdin"],
        input="\n".join(sorted(private_paths | public_paths)) + "\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert set(result.stdout.splitlines()) == private_paths


def test_local_control_constructs_only_unix_stream_sockets() -> None:
    tree = ast.parse((ROOT / "src/grid/operations/local.py").read_text())
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "socket"
    ]
    assert len(calls) == 2  # Client and listener; no extra socket factory.
    for node in calls:
        assert isinstance(node.func, ast.Attribute)
        assert node.func.attr == "socket"
        assert not node.keywords and len(node.args) == 2
        assert [ast.unparse(arg) for arg in node.args] == ["socket.AF_UNIX", "socket.SOCK_STREAM"]
