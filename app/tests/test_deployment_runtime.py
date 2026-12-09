from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient


PROJECT_ROOT = Path(__file__).resolve().parents[2]
APP_DIR = PROJECT_ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def _tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


class RuntimePathIsolationTests(unittest.TestCase):
    def test_golden_e2e_uses_dynamic_debug_port_and_owned_process_tree(self) -> None:
        text = (APP_DIR / "data" / "_e2e_golden.py").read_text(encoding="utf-8")

        self.assertNotIn("wsPort = 19223", text)
        self.assertIn('subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"]', text)
        self.assertNotIn('taskkill", "/IM", "chrome.exe"', text)

    def test_all_mutable_paths_follow_runtime_directory(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zhxb-runtime-contract-") as tmp:
            code = r'''
import json
from pathlib import Path
import api_admin, api_pay, billing_orchestrator, external_api_ledger, mcp_clients
import rate_limit, site_config, snapshot_store, store

paths = {
    "database": store.DB_PATH,
    "snapshots": snapshot_store.SNAPSHOT_FILE,
    "ledger": external_api_ledger.DB_PATH,
    "rate_limit": rate_limit.RATE_FILE,
    "site_config": site_config.CONFIG_PATH,
    "payment_proofs": api_pay.PAYMENT_PROOF_DIR,
    "qcc_cache": mcp_clients.QCC_CACHE_FILE,
    "jh_cache": mcp_clients.JH_CACHE_FILE,
    "billing": mcp_clients.BILLING_FILE,
    "orchestrator_cache": billing_orchestrator.CACHE_DIR,
    "audit_log": api_admin._AUDIT_FILE,
}
print(json.dumps({k: str(Path(v).resolve()) for k, v in paths.items()}))
'''
            env = os.environ.copy()
            env.update({
                "PYTHONPATH": str(APP_DIR),
                "ZHXB_RUNTIME_DATA_DIR": tmp,
                "ZHXB_ENV": "test",
            })
            result = subprocess.run(
                [sys.executable, "-c", code], cwd=PROJECT_ROOT, env=env,
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
            self.assertEqual(0, result.returncode, result.stderr)
            paths = json.loads(result.stdout.strip().splitlines()[-1])
            expected_root = str(Path(tmp).resolve()).casefold()
            for name, value in paths.items():
                with self.subTest(name=name):
                    self.assertTrue(value.casefold().startswith(expected_root), value)

    def test_owned_test_server_preserves_bundled_data_and_stops_its_pid(self) -> None:
        from data._test_server import OwnedTestServer

        before = _tree_hash(APP_DIR / "data")
        with tempfile.TemporaryDirectory(prefix="zhxb-server-contract-") as tmp:
            server = OwnedTestServer(project_root=PROJECT_ROOT, runtime_dir=Path(tmp), preferred_port=8001)
            info = server.start()
            try:
                with urllib.request.urlopen(info.base_url + "/health", timeout=10) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                self.assertEqual("ok", payload["status"])
                self.assertGreater(info.pid, 0)
                self.assertEqual(str(Path(tmp).resolve()), payload["runtime_data_dir"])
                self.assertTrue(server.pid_file.exists())
            finally:
                server.stop()
            self.assertFalse(server.is_owned_process_running())
            self.assertFalse(server.pid_file.exists())
        self.assertEqual(before, _tree_hash(APP_DIR / "data"))


class PublicHostBoundaryTests(unittest.TestCase):
    def _client(self, environment: str = "production") -> TestClient:
        from deployment_config import DeploymentSettings
        from public_security import PublicSecurityMiddleware

        settings = DeploymentSettings(
            environment=environment,
            public_hosts=frozenset({"app.example.cn"}),
            admin_hosts=frozenset({"admin.example.cn"}),
            cors_origins=("https://app.example.cn",),
        )
        app = FastAPI()
        app.add_middleware(PublicSecurityMiddleware, settings=settings)

        @app.get("/health")
        def health() -> dict:
            return {"status": "ok"}

        @app.get("/index.html")
        def index() -> dict:
            return {"page": "public"}

        @app.get("/docs")
        def docs() -> dict:
            return {"page": "docs"}

        @app.get("/admin.html")
        def admin_html() -> dict:
            return {"page": "admin"}

        @app.get("/api/admin/orders")
        def admin_api() -> dict:
            return {"page": "admin-api"}

        @app.get("/api/pay/callback/epay")
        def epay_callback() -> dict:
            return {"ack": "success"}

        @app.get("/api/pay/return/epay")
        def epay_return() -> dict:
            return {"page": "return"}

        return TestClient(app)

    def test_production_rejects_unknown_host(self) -> None:
        response = self._client().get("/health", headers={"Host": "attacker.example"})
        self.assertEqual(400, response.status_code)

    def test_public_host_cannot_access_docs_or_admin(self) -> None:
        client = self._client()
        headers = {"Host": "app.example.cn"}
        self.assertEqual(200, client.get("/index.html", headers=headers).status_code)
        for path in ("/docs", "/openapi.json", "/admin.html", "/admin/console.html", "/api/admin/orders"):
            with self.subTest(path=path):
                self.assertEqual(404, client.get(path, headers=headers).status_code)

    def test_admin_host_can_reach_admin_routes_and_local_mode_stays_usable(self) -> None:
        self.assertEqual(
            200,
            self._client().get("/api/admin/orders", headers={"Host": "admin.example.cn"}).status_code,
        )
        self.assertEqual(
            200,
            self._client("test").get("/health", headers={"Host": "127.0.0.1:8001"}).status_code,
        )

    def test_public_host_allows_epay_callback_and_browser_return(self) -> None:
        client = self._client()
        for path in ("/api/pay/callback/epay", "/api/pay/return/epay"):
            with self.subTest(path=path):
                response = client.get(path, headers={"Host": "app.example.cn"})
                self.assertEqual(200, response.status_code)


class DeploymentAssetTests(unittest.TestCase):
    def test_autostart_uses_current_project_production_env_and_localhost_only(self) -> None:
        script = (PROJECT_ROOT / "autostart_zhixingbao.ps1").read_text(encoding="utf-8")

        self.assertIn('"config"', script)
        self.assertIn('"production.env"', script)
        self.assertIn('ZHXB_SKIP_DOTENV', script)
        self.assertIn('ZHXB_RUNTIME_DATA_DIR', script)
        self.assertIn('--host 127.0.0.1', script)
        self.assertNotIn('--host 0.0.0.0', script)
        self.assertNotIn('Start-Process "http', script)
        self.assertGreaterEqual(script.count('$health.service_id -eq "zhixingbao-h5"'), 2)

    def test_health_exposes_stable_service_identity(self) -> None:
        main_source = (APP_DIR / "main.py").read_text(encoding="utf-8")

        self.assertIn('"service_id": "zhixingbao-h5"', main_source)

    def test_isolated_acceptance_forces_utf8_parent_output(self) -> None:
        driver = (PROJECT_ROOT / "tools" / "run_isolated_release_acceptance.py").read_text(
            encoding="utf-8"
        )

        self.assertIn('sys.stdout.reconfigure(encoding="utf-8"', driver)

    def test_miniapp_webview_uses_fixed_public_https_url(self) -> None:
        index_js = (PROJECT_ROOT / "wechat-miniapp" / "pages" / "index" / "index.js").read_text(
            encoding="utf-8"
        )

        self.assertIn("https://app.example.com/index.html", index_js)
        self.assertNotIn("127.0.0.1", index_js)

    def test_named_tunnel_templates_and_beginner_guide_are_safe(self) -> None:
        required = [
            PROJECT_ROOT / "config" / "production.env.example",
            PROJECT_ROOT / "config" / "cloudflared" / "config.yml.example",
            PROJECT_ROOT / "tools" / "setup-named-tunnel.ps1",
            PROJECT_ROOT / "tools" / "install-cloudflared-service.ps1",
            PROJECT_ROOT / "tools" / "uninstall-cloudflared-service.ps1",
            PROJECT_ROOT / "tools" / "check-deployment.ps1",
            PROJECT_ROOT / "固定域名公网部署傻瓜教程.md",
        ]
        for path in required:
            with self.subTest(path=path.name):
                self.assertTrue(path.is_file(), str(path))

        combined = "\n".join(path.read_text(encoding="utf-8") for path in required)
        for required_text in (
            "app.example.cn", "127.0.0.1", "localhost", "127.0.0.1:8000",
            "Cloudflare Named Tunnel", "大陆服务器", "个人主体", "web-view",
            ".cn", ".net", ".cloud", "EPAY_PID", "EPAY_KEY",
            "/api/pay/callback/epay", "重置",
        ):
            self.assertIn(required_text, combined)
        self.assertNotIn("trycloudflare.com", combined)
        self.assertNotIn("6308", combined)

    def test_deployment_check_loads_secrets_and_production_overrides(self) -> None:
        script = (PROJECT_ROOT / "tools" / "check-deployment.ps1").read_text(encoding="utf-8")

        script.encode("ascii")
        self.assertIn('Join-Path $PSScriptRoot "..\\.env"', script)
        self.assertIn('Join-Path $PSScriptRoot "..\\config\\production.env"', script)
        self.assertIn('$EnvFiles = @((Join-Path $PSScriptRoot "..\\.env"), $EnvFile)', script)
        self.assertIn('$Value = $Value.Split(" #", 2)[0].TrimEnd()', script)
        self.assertIn('$Value = $Value.Trim(\'"\').Trim("\'")', script)
        self.assertIn("DEPLOYMENT_MATRIX_OK", script)

    def test_env_example_contains_runtime_and_public_host_placeholders(self) -> None:
        text = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
        for key in (
            "ZHXB_RUNTIME_DATA_DIR", "ZHXB_PUBLIC_HOSTS", "ZHXB_ADMIN_HOSTS",
            "ZHXB_CORS_ORIGINS", "ZHXB_PUBLIC_BASE_URL", "JINGXIAN_API_BASE=https://www.kqdaas.com",
        ):
            self.assertIn(key, text)

    def test_public_tunnel_keeps_admin_local_and_console_forwards_production_env(self) -> None:
        setup = (PROJECT_ROOT / "tools" / "setup-named-tunnel.ps1").read_text(encoding="utf-8")
        console = (PROJECT_ROOT / "tools" / "ExecuteBaoControl.cs").read_text(encoding="utf-8")
        self.assertNotIn("tunnel route dns $tunnel.id $adminHost", setup)
        self.assertIn("后台仅本机", setup)
        self.assertIn('info.EnvironmentVariables["ZHXB_SKIP_DOTENV"] = "1";', console)
        self.assertIn("foreach (KeyValuePair<string, string> pair in environmentValues)", console)


class ControlConsoleContractTests(unittest.TestCase):
    def test_compiled_console_self_test_reports_readiness_without_starting_service(self) -> None:
        exe = PROJECT_ROOT.parent / "执行宝控制台.exe"
        self.assertTrue(exe.is_file(), str(exe))
        with tempfile.TemporaryDirectory(prefix="zhxb-console-contract-") as tmp:
            output = Path(tmp) / "self-test.json"
            result = subprocess.run(
                [str(exe), "--self-test", str(output)], cwd=PROJECT_ROOT,
                capture_output=True, text=True, encoding="utf-8", timeout=20,
            )
            self.assertEqual(0, result.returncode, result.stderr)
            payload = json.loads(output.read_text(encoding="utf-8-sig"))
            self.assertEqual(str(PROJECT_ROOT.resolve()), payload["project_root"])
            self.assertTrue(Path(payload["python_path"]).is_file())
            self.assertIn("cloudflared_path", payload)
            self.assertIn("named_tunnel_configured", payload)
            self.assertIn("backend_running", payload)
            self.assertFalse(payload["backend_started_by_self_test"])
            self.assertTrue(payload["start_all_supported"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
